import { describe, expect, it } from "vitest";
import { isoInZone, localTime, withinBusinessHours } from "../../src/hours.js";

const hours = {
  timezone: "America/New_York",
  weekly: {
    mon: [{ open: "08:00", close: "17:00" }],
    tue: [{ open: "08:00", close: "12:00" }, { open: "13:00", close: "17:00" }],
    wed: [{ open: "08:00", close: "19:00" }],
    thu: [{ open: "08:00", close: "17:00" }],
    fri: [{ open: "08:00", close: "16:00" }],
    sat: [{ open: "09:00", close: "12:00" }],
    sun: [],
  },
  holidays: ["2030-03-06"],
  after_hours: "agent_with_notice" as const,
};
const slot = (startUtc: string, minutes = 30) => {
  const s = new Date(startUtc);
  return [s, new Date(s.getTime() + minutes * 60_000)] as const;
};

describe("withinBusinessHours", () => {
  it("accepts a slot inside a range, including one ending at closing time", () => {
    expect(withinBusinessHours(...slot("2030-03-04T15:00:00Z"), hours)).toBe(true); // Mon 10:00
    expect(withinBusinessHours(...slot("2030-03-04T21:30:00Z"), hours)).toBe(true); // 16:30-17:00
  });
  it("rejects after hours, before opening, lunch gaps and Sundays", () => {
    expect(withinBusinessHours(...slot("2030-03-04T22:00:00Z"), hours)).toBe(false); // Mon 17:00
    expect(withinBusinessHours(...slot("2030-03-04T12:30:00Z"), hours)).toBe(false); // 07:30
    expect(withinBusinessHours(...slot("2030-03-05T17:30:00Z"), hours)).toBe(false); // Tue 12:30
    expect(withinBusinessHours(...slot("2030-03-10T15:00:00Z"), hours)).toBe(false); // Sun
  });
  it("rejects a slot that runs past closing", () => {
    expect(withinBusinessHours(...slot("2030-03-04T21:45:00Z"), hours)).toBe(false);
  });
  it("rejects holidays even inside the weekly hours", () => {
    expect(withinBusinessHours(...slot("2030-03-06T15:00:00Z"), hours)).toBe(false);
  });
  it("uses the clinic's zone across the DST change", () => {
    // 2030-03-11 is a Monday after DST began: 10:00 EDT is 14:00 UTC.
    expect(withinBusinessHours(...slot("2030-03-11T14:00:00Z"), hours)).toBe(true);
    // Each would flip if EST (UTC-5) were wrongly applied after the change.
    expect(withinBusinessHours(...slot("2030-03-11T12:30:00Z"), hours)).toBe(true); // 08:30 EDT
    expect(withinBusinessHours(...slot("2030-03-11T21:30:00Z"), hours)).toBe(false); // 17:30 EDT
  });
  it("judges the local date, not the UTC date", () => {
    // Fri 2030-03-08 15:30 local = 20:30 UTC (closes 16:00); Sat 01:00 UTC is still Friday 20:00.
    expect(withinBusinessHours(...slot("2030-03-08T20:30:00Z"), hours)).toBe(true);
    expect(withinBusinessHours(...slot("2030-03-09T01:00:00Z"), hours)).toBe(false);
  });
});

describe("isoInZone", () => {
  it("formats with the clinic's offset", () => {
    expect(isoInZone(new Date("2030-03-05T15:00:00Z"), "America/New_York")).toBe(
      "2030-03-05T10:00:00-05:00",
    );
    expect(isoInZone(new Date("2030-07-01T14:00:00Z"), "America/New_York")).toBe(
      "2030-07-01T10:00:00-04:00",
    );
    expect(isoInZone(new Date("2030-07-01T14:00:00Z"), "UTC")).toBe("2030-07-01T14:00:00+00:00");
    expect(localTime(new Date("2030-03-05T15:00:00Z"), "America/New_York").weekday).toBe("tue");
  });
});
