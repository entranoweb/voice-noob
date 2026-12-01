import { describe, it, expect, afterEach, vi } from "vitest";

import "./widget";

const BASE = "https://app.example.test";

function mount(attrs: Record<string, string>): HTMLElement {
  const el = document.createElement("voice-agent");
  el.setAttribute("agent-id", "ag_test123");
  el.setAttribute("base-url", BASE);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  document.body.append(el);
  return el;
}

/** Make the widget's iframe report a window we control, so no page is loaded. */
function fakeFrame(el: HTMLElement): Window {
  const frameWindow = { postMessage: vi.fn() } as unknown as Window;
  const iframe = el.shadowRoot?.querySelector("iframe");
  Object.defineProperty(iframe, "contentWindow", { value: frameWindow });
  return frameWindow;
}

function send(init: { origin: string; source: Window | null; data: unknown }) {
  window.dispatchEvent(
    new MessageEvent("message", { data: init.data, origin: init.origin, source: init.source })
  );
}

const button = (el: HTMLElement) => el.shadowRoot?.getElementById("toggle") as HTMLElement;
const state = { type: "voice-agent:state", state: "listening" };

afterEach(() => {
  document.body.replaceChildren();
});

describe("voice-agent widget messages", () => {
  it("ignores a message from another origin or another window", () => {
    const el = mount({});
    const frame = fakeFrame(el);

    send({ origin: "https://evil.example.test", source: frame, data: state });
    send({ origin: BASE, source: window, data: state });

    expect(button(el).classList.contains("state-listening")).toBe(false);
  });

  it("acts on a message from its own iframe and origin", () => {
    const el = mount({});
    const frame = fakeFrame(el);

    send({ origin: BASE, source: frame, data: state });

    expect(button(el).classList.contains("state-listening")).toBe(true);
  });

  it("only posts start to the widget's own origin", () => {
    const el = mount({});
    const frame = fakeFrame(el);

    button(el).click();

    expect(frame.postMessage).toHaveBeenCalledWith({ type: "voice-agent:start" }, BASE);
  });
});

describe("voice-agent widget markup", () => {
  it("does not let an attribute add markup", () => {
    const el = mount({
      "button-text": '"><img src=x onerror=alert(1)><b id="pwn">',
      position: '"><img src=x>',
      "primary-color": "red;}</style><img src=x>",
    });
    const root = el.shadowRoot as ShadowRoot;

    expect(root.querySelector("img")).toBeNull();
    expect(root.getElementById("pwn")).toBeNull();
    expect(root.getElementById("button-text")?.textContent).toContain("<img");
    expect(root.querySelector(".va-widget-container")?.className).toBe(
      "va-widget-container bottom-right"
    );
    expect(root.querySelector("style")?.textContent).not.toContain("</style>");
  });
});

describe("voice-agent widget saved settings", () => {
  it("applies the saved position, colour and button text sent by its iframe", () => {
    const el = mount({});
    const frame = fakeFrame(el);

    send({
      origin: BASE,
      source: frame,
      data: {
        type: "voice-agent:config",
        position: "top-left",
        primary_color: "#112233",
        button_text: "Ask us",
        theme: "dark",
      },
    });

    const root = el.shadowRoot as ShadowRoot;
    expect(root.querySelector(".va-widget-container")?.className).toContain("top-left");
    expect(root.getElementById("button-text")?.textContent).toBe("Ask us");
    expect(root.querySelector("style")?.textContent).toContain("#112233");
  });

  it("lets an explicit attribute win over the saved setting", () => {
    const el = mount({ position: "bottom-left" });
    const frame = fakeFrame(el);

    send({
      origin: BASE,
      source: frame,
      data: { type: "voice-agent:config", position: "top-left" },
    });

    expect(el.shadowRoot?.querySelector(".va-widget-container")?.className).toContain(
      "bottom-left"
    );
  });

  it("drops an unsafe saved colour", () => {
    const el = mount({});
    const frame = fakeFrame(el);

    send({
      origin: BASE,
      source: frame,
      data: { type: "voice-agent:config", primary_color: "red;}" },
    });

    expect(el.shadowRoot?.querySelector("style")?.textContent).not.toContain("red;}");
  });
});
