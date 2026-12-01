import { describe, expect, it } from "vitest";
import { describePurchaseOutcome, type PhoneNumber } from "../telephony";

const base: PhoneNumber = {
  id: "n1",
  phone_number: "+447700900123",
  friendly_name: null,
  provider: "telnyx",
  capabilities: null,
  assigned_agent_id: null,
};

describe("describePurchaseOutcome", () => {
  it("reports success when the webhook was configured", () => {
    const out = describePurchaseOutcome({ ...base, webhook_configured: true }, base.phone_number);
    expect(out.kind).toBe("success");
  });

  it("reports success for a backend that omits the field", () => {
    expect(describePurchaseOutcome(base, base.phone_number).kind).toBe("success");
  });

  it("warns, and does not claim success, when the webhook was not configured", () => {
    const out = describePurchaseOutcome(
      { ...base, webhook_configured: false, webhook_warning: "carrier refused" },
      base.phone_number
    );
    expect(out.kind).toBe("warning");
    expect(out.message).not.toMatch(/Successfully/);
    expect(out.message).toMatch(/webhook was not set/);
    expect(out.message).toMatch(/Do not buy it again/);
    expect(out.message).toMatch(/carrier refused/);
  });
});
