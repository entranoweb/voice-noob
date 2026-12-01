/**
 * Synthiq Voice Widget - Standalone Web Component
 *
 * This script creates a floating voice chat widget that can be embedded on any website.
 * Usage:
 *   <script src="https://app.synthiqvoice.com/widget/v1/widget.js" defer></script>
 *   <voice-agent agent-id="ag_xK9mN2pQ"></voice-agent>
 */

type AgentState = "idle" | "listening" | "thinking" | "speaking";

// Styles for the widget
const styles = `
  .va-widget-container {
    position: fixed;
    z-index: 9999;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }

  .va-widget-container.bottom-right {
    bottom: 20px;
    right: 20px;
  }

  .va-widget-container.bottom-left {
    bottom: 20px;
    left: 20px;
  }

  .va-widget-container.top-right {
    top: 20px;
    right: 20px;
  }

  .va-widget-container.top-left {
    top: 20px;
    left: 20px;
  }

  .va-widget-button {
    display: flex;
    align-items: center;
    gap: 8px;
    padding: 12px 20px;
    background: var(--va-primary, #6366f1);
    color: white;
    border: none;
    border-radius: 50px;
    cursor: pointer;
    box-shadow: 0 4px 24px rgba(0, 0, 0, 0.15), 0 0 0 0 var(--va-glow-color, rgba(99, 102, 241, 0));
    transition: all 0.3s ease;
    font-size: 14px;
    font-weight: 500;
  }

  .va-widget-button:hover {
    transform: scale(1.05);
    box-shadow: 0 6px 32px rgba(0, 0, 0, 0.2), 0 0 16px 4px var(--va-glow-color, rgba(99, 102, 241, 0.3));
  }

  .va-widget-button:active {
    transform: scale(0.98);
  }

  .va-widget-button svg {
    width: 18px;
    height: 18px;
  }

  .va-widget-orb {
    width: 36px;
    height: 36px;
    border-radius: 50%;
    position: relative;
    overflow: hidden;
    transition: transform 0.2s ease, box-shadow 0.2s ease;
  }

  .va-widget-orb-gradient {
    position: absolute;
    inset: 0;
    border-radius: 50%;
    background: conic-gradient(
      from 180deg,
      var(--va-primary, #6366f1) 0deg,
      var(--va-primary-60, #6366f188) 90deg,
      var(--va-primary-30, #6366f144) 180deg,
      var(--va-primary-60, #6366f188) 270deg,
      var(--va-primary, #6366f1) 360deg
    );
    transition: opacity 0.3s ease;
  }

  .va-widget-orb-gradient.animated {
    animation: va-spin 3s linear infinite;
  }

  .va-widget-orb-inner {
    position: absolute;
    inset: 3px;
    border-radius: 50%;
    background: white;
    transition: background-color 0.3s ease;
  }

  .va-widget-orb-dot {
    position: absolute;
    inset: 6px;
    border-radius: 50%;
    background: var(--va-primary, #6366f1);
    opacity: 0.4;
    transition: all 0.2s ease;
  }

  .va-widget-orb-dot.active {
    opacity: 0.8;
    transform: scale(1.1);
  }

  /* State-based styling */
  .va-widget-button.state-listening {
    --va-glow-color: rgba(34, 197, 94, 0.4);
    box-shadow: 0 4px 24px rgba(0, 0, 0, 0.15), 0 0 12px 4px var(--va-glow-color);
  }

  .va-widget-button.state-listening .va-widget-orb-dot {
    background: #22c55e;
    opacity: 0.9;
    animation: va-pulse 1.5s ease-in-out infinite;
  }

  .va-widget-button.state-thinking {
    --va-glow-color: rgba(251, 191, 36, 0.4);
    box-shadow: 0 4px 24px rgba(0, 0, 0, 0.15), 0 0 12px 4px var(--va-glow-color);
  }

  .va-widget-button.state-thinking .va-widget-orb-dot {
    background: #fbbf24;
    opacity: 0.9;
    animation: va-think-pulse 0.8s ease-in-out infinite;
  }

  .va-widget-button.state-speaking {
    --va-glow-color: rgba(59, 130, 246, 0.4);
    box-shadow: 0 4px 24px rgba(0, 0, 0, 0.15), 0 0 12px 4px var(--va-glow-color);
  }

  .va-widget-button.state-speaking .va-widget-orb-dot {
    background: #3b82f6;
    opacity: 0.9;
    animation: va-speak-pulse 0.3s ease-in-out infinite;
  }

  .va-widget-popup {
    position: absolute;
    bottom: 60px;
    right: 0;
    width: 380px;
    height: 520px;
    background: transparent;
    overflow: hidden;
    opacity: 0;
    transform: translateY(20px) scale(0.95);
    transition: all 0.3s ease;
    pointer-events: none;
  }

  .va-widget-popup.open {
    opacity: 1;
    transform: translateY(0) scale(1);
    pointer-events: auto;
  }

  .va-widget-popup iframe {
    width: 100%;
    height: 100%;
    border: none;
  }

  .va-widget-branding {
    text-align: center;
    font-size: 11px;
    color: #9ca3af;
    margin-top: 8px;
  }

  .va-widget-branding a {
    color: var(--va-primary, #6366f1);
    text-decoration: none;
  }

  @keyframes va-spin {
    from { transform: rotate(0deg); }
    to { transform: rotate(360deg); }
  }

  @keyframes va-pulse {
    0%, 100% { transform: scale(1); opacity: 0.9; }
    50% { transform: scale(1.15); opacity: 1; }
  }

  @keyframes va-think-pulse {
    0%, 100% { transform: scale(1); opacity: 0.7; }
    50% { transform: scale(1.1); opacity: 1; }
  }

  @keyframes va-speak-pulse {
    0%, 100% { transform: scale(1); }
    50% { transform: scale(1.2); }
  }

  @media (max-width: 480px) {
    .va-widget-popup {
      position: fixed;
      inset: 0;
      width: 100%;
      height: 100%;
      border-radius: 0;
      bottom: 0;
      right: 0;
    }
  }
`;

const POSITIONS = ["bottom-right", "bottom-left", "top-right", "top-left"] as const;
const THEMES = ["light", "dark", "auto"] as const;
const AGENT_STATES: readonly string[] = ["idle", "listening", "thinking", "speaking"];
const DEFAULT_COLOR = "#6366f1";
const DEFAULT_BUTTON_TEXT = "Voice Chat";
const MAX_BUTTON_TEXT = 60;

function oneOf<T extends string>(value: unknown, allowed: readonly T[]): T | null {
  return typeof value === "string" && (allowed as readonly string[]).includes(value)
    ? (value as T)
    : null;
}

/** A 3 or 6 digit hex colour, or null. Anything else would be CSS injection. */
function safeColor(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const v = value.trim();
  return /^#(?:[0-9a-f]{3}|[0-9a-f]{6})$/i.test(v) ? v : null;
}

function safeButtonText(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const v = value.trim().slice(0, MAX_BUTTON_TEXT);
  return v === "" ? null : v;
}

/** Public ids are url-safe tokens; anything else is not an agent id. */
function safeAgentId(value: unknown): string | null {
  return typeof value === "string" && /^[A-Za-z0-9_-]{1,64}$/.test(value) ? value : null;
}

/** The origin of an http(s) URL, or null. Paths, credentials and queries are dropped. */
function safeOrigin(value: string): string | null {
  try {
    const url = new URL(value);
    return url.protocol === "http:" || url.protocol === "https:" ? url.origin : null;
  } catch {
    return null;
  }
}

class VoiceAgentElement extends HTMLElement {
  private shadow: ShadowRoot;
  private isOpen = false;
  private agentId: string | null = null;
  // An explicit attribute on the tag wins; the saved embed settings (sent by the
  // widget page once it has loaded them) fill in everything the tag leaves out.
  private attr: { position?: string; theme?: string; buttonText?: string; color?: string } = {};
  private saved: { position?: string; theme?: string; buttonText?: string; color?: string } = {};
  private baseUrl: string = "";
  private currentState: AgentState = "idle";
  private messageHandler: ((event: MessageEvent) => void) | null = null;
  private iframe: HTMLIFrameElement | null = null;
  private styleEl: HTMLStyleElement | null = null;
  private containerEl: HTMLElement | null = null;

  constructor() {
    super();
    this.shadow = this.attachShadow({ mode: "open" });
  }

  static get observedAttributes() {
    return ["agent-id", "position", "theme", "button-text", "base-url", "primary-color"];
  }

  private get position(): string {
    return this.attr.position ?? this.saved.position ?? "bottom-right";
  }
  private get buttonText(): string {
    return this.attr.buttonText ?? this.saved.buttonText ?? DEFAULT_BUTTON_TEXT;
  }
  private get primaryColor(): string {
    return this.attr.color ?? this.saved.color ?? DEFAULT_COLOR;
  }

  private readAttributes() {
    this.agentId = safeAgentId(this.getAttribute("agent-id"));
    this.attr = {
      position: oneOf(this.getAttribute("position"), POSITIONS) ?? undefined,
      theme: oneOf(this.getAttribute("theme"), THEMES) ?? undefined,
      buttonText: safeButtonText(this.getAttribute("button-text")) ?? undefined,
      color: safeColor(this.getAttribute("primary-color")) ?? undefined,
    };
    const base = this.getAttribute("base-url");
    this.baseUrl = (base ? safeOrigin(base) : null) ?? this.detectBaseUrl();
  }

  attributeChangedCallback() {
    if (this.isConnected) {
      this.readAttributes();
      this.render();
    }
  }

  connectedCallback() {
    this.readAttributes();
    this.render();

    this.messageHandler = (event: MessageEvent) => this.handleMessage(event);
    window.addEventListener("message", this.messageHandler);
  }

  disconnectedCallback() {
    if (this.messageHandler) {
      window.removeEventListener("message", this.messageHandler);
      this.messageHandler = null;
    }
  }

  private detectBaseUrl(): string {
    // Try to detect base URL from the script src
    const scripts = document.getElementsByTagName("script");
    for (const script of scripts) {
      if (script.src?.includes("widget")) {
        const origin = safeOrigin(script.src);
        if (origin) return origin;
      }
    }
    // Fallback to current origin
    return window.location.origin;
  }

  private hexToHSL(hex: string): { h: number; s: number; l: number } {
    const full = hex.length === 4 ? `#${[...hex.slice(1)].map((c) => c + c).join("")}` : hex;
    const result = /^#?([a-f\d]{2})([a-f\d]{2})([a-f\d]{2})$/i.exec(full);
    if (!result?.[1] || !result[2] || !result[3]) return { h: 0, s: 0, l: 50 };

    const r = parseInt(result[1], 16) / 255;
    const g = parseInt(result[2], 16) / 255;
    const b = parseInt(result[3], 16) / 255;

    const max = Math.max(r, g, b);
    const min = Math.min(r, g, b);
    let h = 0;
    let s = 0;
    const l = (max + min) / 2;

    if (max !== min) {
      const d = max - min;
      s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
      switch (max) {
        case r:
          h = ((g - b) / d + (g < b ? 6 : 0)) / 6;
          break;
        case g:
          h = ((b - r) / d + 2) / 6;
          break;
        case b:
          h = ((r - g) / d + 4) / 6;
          break;
      }
    }

    return { h: Math.round(h * 360), s: Math.round(s * 100), l: Math.round(l * 100) };
  }

  private buildCss(): string {
    const color = this.primaryColor;
    const hsl = this.hexToHSL(color);
    const primary60 = `hsla(${hsl.h}, ${hsl.s}%, ${hsl.l}%, 0.53)`;
    const primary30 = `hsla(${hsl.h}, ${hsl.s}%, ${hsl.l}%, 0.27)`;
    const customStyles = styles
      .replace(/var\(--va-primary, #6366f1\)/g, color)
      .replace(/var\(--va-primary-60, #6366f188\)/g, primary60)
      .replace(/var\(--va-primary-30, #6366f144\)/g, primary30);
    return `:host { --va-primary: ${color}; --va-primary-60: ${primary60}; --va-primary-30: ${primary30}; }\n${customStyles}`;
  }

  private el<K extends keyof HTMLElementTagNameMap>(
    tag: K,
    className?: string,
    id?: string
  ): HTMLElementTagNameMap[K] {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (id) node.id = id;
    return node;
  }

  /**
   * Built with createElement and textContent, never innerHTML: every value that
   * reaches the page is either a fixed string, a member of an allow-list, or
   * set as a property, so a hostile attribute on the host page cannot add markup.
   */
  private render() {
    if (!this.agentId) {
      console.error("VoiceAgent: a valid agent-id attribute is required");
      return;
    }

    this.shadow.replaceChildren();

    this.styleEl = this.el("style");
    this.styleEl.textContent = this.buildCss();

    const container = this.el("div", `va-widget-container ${this.position}`);
    this.containerEl = container;

    const popup = this.el("div", "va-widget-popup", "popup");
    const iframe = this.el("iframe");
    const src = new URL(`/embed/${encodeURIComponent(this.agentId)}`, this.baseUrl);
    if (this.attr.theme) src.searchParams.set("theme", this.attr.theme);
    src.searchParams.set("autostart", "true");
    iframe.src = src.toString();
    iframe.allow = "microphone";
    iframe.title = "Voice Agent";
    this.iframe = iframe;
    popup.append(iframe);

    const wrapper = this.el("div", "va-widget-button-wrapper");
    const button = this.el("button", "va-widget-button", "toggle");
    const orb = this.el("div", "va-widget-orb", "orb");
    orb.append(
      this.el("div", "va-widget-orb-gradient", "orb-gradient"),
      this.el("div", "va-widget-orb-inner"),
      this.el("div", "va-widget-orb-dot", "orb-dot")
    );
    const label = this.el("span", undefined, "button-text");
    label.textContent = this.buttonText;
    button.append(orb, label);

    const branding = this.el("div", "va-widget-branding");
    const link = this.el("a");
    link.href = "https://synthiq.io";
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = "Synthiq Voice";
    branding.append("Powered by ", link);

    wrapper.append(button, branding);
    container.append(popup, wrapper);
    this.shadow.append(this.styleEl, container);

    button.addEventListener("click", () => this.toggle());
  }

  /** Apply settings the widget page loaded from the saved embed config. */
  private applySavedConfig(data: Record<string, unknown>) {
    this.saved = {
      position: oneOf(data.position, POSITIONS) ?? undefined,
      theme: oneOf(data.theme, THEMES) ?? undefined,
      buttonText: safeButtonText(data.button_text) ?? undefined,
      color: safeColor(data.primary_color) ?? undefined,
    };
    // Update in place: re-rendering would reload the iframe and drop the call.
    if (this.styleEl) this.styleEl.textContent = this.buildCss();
    if (this.containerEl) this.containerEl.className = `va-widget-container ${this.position}`;
    const label = this.shadow.getElementById("button-text");
    if (label) label.textContent = this.isOpen ? "Close" : this.buttonText;
  }

  /** The window and origin the widget page is served from; messages must match both. */
  private frameWindow(): Window | null {
    return this.iframe?.contentWindow ?? null;
  }

  private toggle() {
    this.isOpen = !this.isOpen;
    const popup = this.shadow.getElementById("popup");
    const buttonText = this.shadow.getElementById("button-text");
    const orbGradient = this.shadow.getElementById("orb-gradient");
    const orbDot = this.shadow.getElementById("orb-dot");

    if (popup) {
      popup.classList.toggle("open", this.isOpen);
    }

    if (buttonText) {
      buttonText.textContent = this.isOpen ? "Close" : this.buttonText;
    }

    if (orbGradient) {
      orbGradient.classList.toggle("animated", this.isOpen);
    }

    if (orbDot) {
      orbDot.classList.toggle("active", this.isOpen);
    }

    // Send message to iframe to restart session when opening. Addressed to the
    // widget page's own origin, so no other page can receive it.
    const target = this.frameWindow();
    if (this.isOpen && target) {
      target.postMessage({ type: "voice-agent:start" }, this.baseUrl);
    }

    // Reset state when closing
    if (!this.isOpen) {
      this.updateState("idle");
    }
  }

  private updateState(state: AgentState) {
    this.currentState = state;
    const button = this.shadow.getElementById("toggle");

    if (button) {
      // Remove all state classes
      button.classList.remove("state-idle", "state-listening", "state-thinking", "state-speaking");
      // Add current state class
      if (state !== "idle") {
        button.classList.add(`state-${state}`);
      }
    }
  }

  private handleMessage(event: MessageEvent) {
    // Only the widget's own iframe, served from the widget's own origin, may
    // drive it. Any other frame or page on the host site can post a message.
    const source = this.frameWindow();
    if (!source || event.source !== source || event.origin !== this.baseUrl) return;

    const data: unknown = event.data;
    if (!data || typeof data !== "object") return;
    const message = data as Record<string, unknown>;

    // Handle close request
    if (message.type === "voice-agent:close") {
      if (this.isOpen) {
        this.toggle();
      }
      return;
    }

    // Saved embed settings
    if (message.type === "voice-agent:config") {
      this.applySavedConfig(message);
      return;
    }

    // Handle state updates from embed
    if (message.type === "voice-agent:state") {
      if (typeof message.state === "string" && AGENT_STATES.includes(message.state)) {
        this.updateState(message.state as AgentState);
      }
      return;
    }

    // Handle audio level updates for dynamic effects
    if (message.type === "voice-agent:audio-level" && typeof message.level === "number") {
      this.updateAudioLevel(Math.min(1, Math.max(0, message.level)));
    }
  }

  private updateAudioLevel(level: number) {
    const orb = this.shadow.getElementById("orb");
    const button = this.shadow.getElementById("toggle");

    if (orb && this.isOpen) {
      // Scale orb based on audio level
      const scale = 1 + level * 0.2;
      orb.style.transform = `scale(${scale})`;
    }

    if (button && this.isOpen && this.currentState === "speaking") {
      // Dynamic glow intensity based on audio level
      const glowSize = 12 + level * 12;
      const glowOpacity = 0.4 + level * 0.4;
      button.style.boxShadow = `0 4px 24px rgba(0, 0, 0, 0.15), 0 0 ${glowSize}px ${glowSize / 2}px rgba(59, 130, 246, ${glowOpacity})`;
    }
  }
}

// Register the custom element
if (!customElements.get("voice-agent")) {
  customElements.define("voice-agent", VoiceAgentElement);
}

// Export for potential module usage
export { VoiceAgentElement };
