import { afterEach, describe, expect, it, vi } from "vitest";
import { relative, relativePast, stateLabel, stateTone, timecode } from "../lib/format";

afterEach(() => vi.useRealTimers());

describe("relative time", () => {
  it("never reports a future timestamp as an elapsed time", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-01-01T12:00:00Z"));
    // A retry scheduled 30 seconds ahead used to render as "0m ago".
    expect(relative("2026-01-01T12:00:30Z")).toBe("in a moment");
    expect(relative("2026-01-01T12:05:00Z")).toBe("in 5m");
    expect(relative("2026-01-01T13:00:00Z")).toBe("in 1h");
    expect(relative("2026-01-02T12:00:00Z")).toBe("in 1d");
  });

  it("reports the past with an explicit direction", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-01-01T12:00:00Z"));
    expect(relative("2026-01-01T11:59:30Z")).toBe("just now");
    expect(relative("2026-01-01T11:55:00Z")).toBe("5m ago");
    expect(relative("2026-01-01T09:00:00Z")).toBe("3h ago");
  });

  it("treats missing or unparseable input as unknown, not as now", () => {
    expect(relative(null)).toBe("—");
    expect(relative("not a date")).toBe("—");
    expect(relativePast(undefined)).toBe("—");
  });
});

describe("state presentation", () => {
  it("labels every terminal clip state and tones the failures differently", () => {
    expect(stateLabel("AWAITING_REVIEW")).toBe("Awaiting review");
    expect(stateTone("QA_FAILED")).toBe("bad");
    expect(stateTone("PUBLISHED")).toBe("good");
    expect(stateTone("RENDERING")).toBe("busy");
  });

  it("falls back to humanised text for an unknown state instead of raw enum noise", () => {
    expect(stateLabel("SOME_NEW_STATE")).toBe("some new state");
    expect(stateTone("SOME_NEW_STATE")).toBe("neutral");
  });
});

describe("timecode", () => {
  it("formats clip offsets as mm:ss.d", () => {
    expect(timecode(0)).toBe("00:00.0");
    expect(timecode(11800)).toBe("00:11.8");
    expect(timecode(66123)).toBe("01:06.1");
  });
});
