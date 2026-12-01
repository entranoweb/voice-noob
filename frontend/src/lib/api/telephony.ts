/**
 * API client for telephony management (phone numbers, calls)
 */

import { authFetch, getAuthHeaders } from "@/lib/auth-session";
import { responseErrorMessage } from "@/lib/api-errors";

const API_BASE = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

/**
 * Fetch with timeout to prevent hanging requests
 */
async function fetchWithTimeout(
  url: string,
  options: RequestInit = {},
  timeoutMs = 15000
): Promise<Response> {
  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), timeoutMs);

  // Merge auth headers with any provided headers
  const headers = {
    ...getAuthHeaders(),
    ...(options.headers ?? {}),
  };

  try {
    const response = await authFetch(url, {
      ...options,
      headers,
      signal: controller.signal,
    });
    return response;
  } catch (error) {
    if (error instanceof Error && error.name === "AbortError") {
      throw new Error("Request timed out - please check if the backend is running");
    }
    throw error;
  } finally {
    clearTimeout(timeoutId);
  }
}

export type Provider = "twilio" | "telnyx";

export interface PhoneNumber {
  id: string;
  phone_number: string;
  friendly_name: string | null;
  provider: string;
  capabilities: {
    voice?: boolean;
    sms?: boolean;
    mms?: boolean;
  } | null;
  assigned_agent_id: string | null;
  /** False when pointing the carrier number at our webhook failed. Absent on older backends. */
  webhook_configured?: boolean;
  webhook_warning?: string | null;
}

export interface SearchPhoneNumbersRequest {
  provider: Provider;
  country?: string;
  area_code?: string;
  contains?: string;
  limit?: number;
}

export interface PurchasePhoneNumberRequest {
  provider: Provider;
  phone_number: string;
}

export interface InitiateCallRequest {
  to_number: string;
  from_number: string;
  agent_id: string;
}

export interface CallResponse {
  call_id: string;
  call_control_id: string | null;
  from_number: string;
  to_number: string;
  direction: "inbound" | "outbound";
  status: string;
  agent_id: string | null;
}

/**
 * List all phone numbers for the user's account
 */
export async function listPhoneNumbers(
  provider: Provider,
  workspaceId: string
): Promise<PhoneNumber[]> {
  const response = await fetchWithTimeout(
    `${API_BASE}/api/v1/telephony/phone-numbers?provider=${provider}&workspace_id=${workspaceId}`
  );

  if (!response.ok) {
    // 400 typically means provider not configured - return empty array silently
    if (response.status === 400 || response.status === 422) {
      return [];
    }
    throw new Error(await responseErrorMessage(response, "Failed to list phone numbers"));
  }

  return response.json();
}

/**
 * Search for available phone numbers to purchase
 */
export async function searchPhoneNumbers(
  request: SearchPhoneNumbersRequest,
  workspaceId: string
): Promise<PhoneNumber[]> {
  const response = await fetchWithTimeout(
    `${API_BASE}/api/v1/telephony/phone-numbers/search?workspace_id=${workspaceId}`,
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        provider: request.provider,
        country: request.country ?? "US",
        area_code: request.area_code,
        contains: request.contains,
        limit: request.limit ?? 10,
      }),
    }
  );

  if (!response.ok) {
    throw new Error(await responseErrorMessage(response, "Failed to search phone numbers"));
  }

  return response.json();
}

/**
 * Purchase a phone number
 */
export async function purchasePhoneNumber(
  request: PurchasePhoneNumberRequest,
  workspaceId: string
): Promise<PhoneNumber> {
  const response = await fetchWithTimeout(
    `${API_BASE}/api/v1/telephony/phone-numbers/purchase?workspace_id=${workspaceId}`,
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify(request),
    }
  );

  if (!response.ok) {
    throw new Error(await responseErrorMessage(response, "Failed to purchase phone number"));
  }

  return response.json();
}

export type PurchaseOutcome = { kind: "success" | "warning"; message: string };

/**
 * What to tell the user after a purchase. The number can be bought while the
 * carrier webhook was not set; that must never be reported as plain success,
 * because calls to the number will not reach the agent.
 */
export function describePurchaseOutcome(result: PhoneNumber, requested: string): PurchaseOutcome {
  const label = result.phone_number || requested;
  if (result.webhook_configured === false) {
    return {
      kind: "warning",
      message:
        `${label} was purchased, but the carrier webhook was not set, so calls to it will not ` +
        `reach your agent yet. Do not buy it again. Use "Reconnect webhook" on the number's menu ` +
        `to retry, or set its voice webhook in your ${result.provider || "carrier"} console; ` +
        `the number will not take calls until this is done.` +
        (result.webhook_warning ? ` (${result.webhook_warning})` : ""),
    };
  }
  return { kind: "success", message: `Successfully purchased ${label}` };
}

/**
 * Re-run the webhook configuration for a number that is already owned.
 * Resolves with the backend's verdict; whether it worked is `webhook_configured`.
 */
export async function reconnectPhoneNumberWebhook(
  phoneNumberId: string,
  provider: Provider,
  workspaceId: string
): Promise<PhoneNumber> {
  const response = await fetchWithTimeout(
    `${API_BASE}/api/v1/telephony/phone-numbers/${encodeURIComponent(phoneNumberId)}/webhook?provider=${provider}&workspace_id=${workspaceId}`,
    { method: "POST" }
  );

  if (!response.ok) {
    throw new Error(await responseErrorMessage(response, "Failed to reconnect webhook"));
  }

  return response.json();
}

/**
 * What to tell the user after a reconnect. Success only when the backend says
 * `webhook_configured` is exactly true: a missing field is not a confirmation.
 */
export function describeReconnectOutcome(result: PhoneNumber): PurchaseOutcome {
  const label = result.phone_number;
  if (result.webhook_configured === true) {
    return { kind: "success", message: `Webhook connected for ${label}` };
  }
  return {
    kind: "warning",
    message:
      `The webhook for ${label} is still not connected, so calls to it will not reach your ` +
      `agent.` +
      (result.webhook_warning ? ` (${result.webhook_warning})` : ""),
  };
}

/**
 * Release a phone number
 */
export async function releasePhoneNumber(
  phoneNumberId: string,
  provider: Provider,
  workspaceId: string
): Promise<void> {
  const response = await fetchWithTimeout(
    `${API_BASE}/api/v1/telephony/phone-numbers/${phoneNumberId}?provider=${provider}&workspace_id=${workspaceId}`,
    {
      method: "DELETE",
    }
  );

  if (!response.ok) {
    throw new Error(await responseErrorMessage(response, "Failed to release phone number"));
  }
}

/**
 * Initiate an outbound call
 */
export async function initiateCall(request: InitiateCallRequest): Promise<CallResponse> {
  const response = await fetchWithTimeout(`${API_BASE}/api/v1/telephony/calls`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
    },
    body: JSON.stringify(request),
  });

  if (!response.ok) {
    throw new Error(await responseErrorMessage(response, "Failed to initiate call"));
  }

  return response.json();
}

/**
 * Hang up an active call
 */
export async function hangupCall(callId: string, provider: Provider): Promise<void> {
  const response = await fetchWithTimeout(
    `${API_BASE}/api/v1/telephony/calls/${callId}/hangup?provider=${provider}`,
    {
      method: "POST",
    }
  );

  if (!response.ok) {
    throw new Error(await responseErrorMessage(response, "Failed to hang up call"));
  }
}
