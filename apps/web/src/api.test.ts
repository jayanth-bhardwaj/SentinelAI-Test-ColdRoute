import { describe, expect, it } from "vitest";
import { formatAge, formatTempC } from "./api";

describe("display formatters", () => {
  it("formats millidegrees Celsius accurately", () => {
    expect(formatTempC(9400)).toBe("9.4 °C");
    expect(formatTempC(2000)).toBe("2.0 °C");
    expect(formatTempC(-1500)).toBe("-1.5 °C");
    expect(formatTempC(null)).toBe("—");
  });

  it("formats sample and contact ages", () => {
    expect(formatAge(8)).toBe("8s ago");
    expect(formatAge(130)).toBe("2m 10s ago");
    expect(formatAge(null)).toBe("—");
  });
});
