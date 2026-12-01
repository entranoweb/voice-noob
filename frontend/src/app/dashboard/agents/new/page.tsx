import { redirect } from "next/navigation";

/**
 * The old all-in-one form offered ElevenLabs, Deepgram, Anthropic, Gemini and GPT-4o.
 * None of them exist: every agent runs on OpenAI Realtime. The wizard is the one place
 * agents are created.
 */
export default function NewAgentPage() {
  redirect("/dashboard/agents/create-agent");
}
