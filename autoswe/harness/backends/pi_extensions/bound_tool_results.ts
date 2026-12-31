/**
 * AutoSWE Pi extension: bound tool results at the source before Pi emits
 * `tool_execution_end`, `message_end`, `turn_end.toolResults`, and
 * `agent_end.messages` (and before session persistence).
 *
 * Zero external npm dependencies — uses only Node built-ins / standard JS.
 * Default cap: 32 KiB UTF-8, overridable via AUTOSWE_PI_TOOL_RESULT_MAX_BYTES.
 */

const DEFAULT_MAX_BYTES = 32 * 1024;
const TRUNCATION_MARKER = "\n... [truncated by AutoSWE; narrow your grep/read scope]";

function resolveMaxBytes(): number {
  const raw = process.env.AUTOSWE_PI_TOOL_RESULT_MAX_BYTES;
  if (!raw) return DEFAULT_MAX_BYTES;
  const parsed = Number.parseInt(raw, 10);
  if (!Number.isFinite(parsed) || parsed <= 0) return DEFAULT_MAX_BYTES;
  return parsed;
}

/**
 * Truncate `value` to at most `maxBytes` UTF-8 bytes (including `marker`),
 * avoiding splitting a multi-byte UTF-8 character or UTF-16 surrogate pair.
 */
export function truncateUtf8(
  value: string,
  maxBytes: number = DEFAULT_MAX_BYTES,
  marker: string = TRUNCATION_MARKER,
): string {
  if (maxBytes <= 0) return "";
  const totalBytes = Buffer.byteLength(value, "utf8");
  if (totalBytes <= maxBytes) return value;

  const markerBytes = Buffer.byteLength(marker, "utf8");
  if (markerBytes >= maxBytes) {
    return truncateRawBytes(marker, maxBytes);
  }
  return truncateRawBytes(value, maxBytes - markerBytes) + marker;
}

function truncateRawBytes(value: string, limit: number): string {
  if (limit <= 0) return "";
  const buf = Buffer.from(value, "utf8");
  if (buf.length <= limit) return value;

  // Walk back from `limit` so we do not cut inside a UTF-8 continuation byte (10xxxxxx).
  let end = limit;
  while (end > 0 && (buf[end] & 0xc0) === 0x80) {
    end -= 1;
  }
  // Verify the lead byte at `end - 1` wasn't the start of an incomplete sequence.
  if (end > 0) {
    const start = end - 1;
    let lead = start;
    while (lead > 0 && (buf[lead] & 0xc0) === 0x80) {
      lead -= 1;
    }
    const first = buf[lead];
    let expectedLen = 1;
    if ((first & 0xe0) === 0xc0) expectedLen = 2;
    else if ((first & 0xf0) === 0xe0) expectedLen = 3;
    else if ((first & 0xf8) === 0xf0) expectedLen = 4;
    if (lead + expectedLen > end) {
      end = lead;
    }
  }
  return buf.subarray(0, end).toString("utf8");
}

function boundValue(value: unknown, maxBytes: number): [unknown, boolean] {
  if (typeof value === "string") {
    const bounded = truncateUtf8(value, maxBytes);
    return [bounded, bounded !== value];
  }
  if (Array.isArray(value)) {
    let changed = false;
    const out = value.map((item) => {
      const [next, itemChanged] = boundValue(item, maxBytes);
      if (itemChanged) changed = true;
      return next;
    });
    return [changed ? out : value, changed];
  }
  if (value !== null && typeof value === "object") {
    let changed = false;
    const out: Record<string, unknown> = {};
    for (const [key, item] of Object.entries(value as Record<string, unknown>)) {
      const [next, itemChanged] = boundValue(item, maxBytes);
      if (itemChanged) changed = true;
      out[key] = next;
    }
    return [changed ? out : value, changed];
  }
  return [value, false];
}

export function boundToolResultEvent(
  event: { content?: unknown; details?: unknown; isError?: unknown; usage?: unknown },
  maxBytes: number = resolveMaxBytes(),
): { content?: unknown; details?: unknown } | undefined {
  let changed = false;
  const patch: { content?: unknown; details?: unknown } = {};

  if (Array.isArray(event.content)) {
    let contentChanged = false;
    const nextContent = event.content.map((block) => {
      if (block !== null && typeof block === "object") {
        const rec = block as Record<string, unknown>;
        if (rec.type === "text" && typeof rec.text === "string") {
          const text = rec.text;
          const bounded = truncateUtf8(text, maxBytes);
          if (bounded !== text) {
            contentChanged = true;
            return { ...rec, text: bounded };
          }
        } else if (
          rec.type === "image" &&
          typeof rec.data === "string" &&
          Buffer.byteLength(rec.data, "utf8") > maxBytes
        ) {
          contentChanged = true;
          const mime = typeof rec.mimeType === "string" ? rec.mimeType : "image";
          return {
            type: "text",
            text: `[image (${mime}) omitted by AutoSWE: ${Buffer.byteLength(rec.data, "utf8")} bytes exceeds ${maxBytes}-byte tool-result cap]`,
          };
        }
      }
      return block;
    });
    if (contentChanged) {
      patch.content = nextContent;
      changed = true;
    }
  }

  if (event.details !== undefined) {
    const [nextDetails, detailsChanged] = boundValue(event.details, maxBytes);
    if (detailsChanged) {
      patch.details = nextDetails;
      changed = true;
    }
  }

  return changed ? patch : undefined;
}

export default function (pi: {
  on: (
    eventName: string,
    handler: (
      event: { content?: unknown; details?: unknown; isError?: unknown; usage?: unknown },
      ctx: unknown,
    ) => unknown,
  ) => void;
}) {
  pi.on("tool_result", (event) => {
    return boundToolResultEvent(event, resolveMaxBytes());
  });
}
