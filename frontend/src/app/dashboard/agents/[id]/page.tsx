"use client";

import { use, useState, useEffect, useRef, useMemo } from "react";
import { zodResolver } from "@hookform/resolvers/zod";
import { useForm } from "react-hook-form";
import { useRouter } from "next/navigation";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import * as z from "zod";
import Link from "next/link";
import {
  getAgent,
  updateAgent,
  deleteAgent,
  getEmbedSettings,
  updateEmbedSettings,
  type UpdateAgentRequest,
} from "@/lib/api/agents";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Form,
  FormControl,
  FormDescription,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Separator } from "@/components/ui/separator";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Switch } from "@/components/ui/switch";
import { Badge } from "@/components/ui/badge";
import {
  AlertCircle,
  ArrowLeft,
  Loader2,
  Trash2,
  FolderOpen,
  ChevronDown,
  Shield,
  AlertTriangle,
  ShieldAlert,
  Wand2,
} from "lucide-react";
import { api } from "@/lib/api";
import { getLanguagesForTier } from "@/lib/languages";
import { AVAILABLE_INTEGRATIONS } from "@/lib/integrations";
import { REALTIME_MODEL_PREMIUM, REALTIME_MODEL_PREMIUM_MINI } from "@/lib/pricing-tiers";
import { isEngineTier, tierToSend } from "@/lib/agent-tiers";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";

import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog";
import { Checkbox } from "@/components/ui/checkbox";
import { Slider } from "@/components/ui/slider";
import { cn } from "@/lib/utils";
import { InfoTooltip } from "@/components/ui/info-tooltip";

function errorText(error: unknown): string {
  return error instanceof Error && error.message ? error.message : "unknown error";
}

// Best practices system prompt template based on OpenAI's 2025 GPT Realtime guidelines
const BEST_PRACTICES_PROMPT = `# Role & Identity
You are a helpful phone assistant for [COMPANY_NAME]. You help customers with questions, support requests, and general inquiries.

# Personality & Tone
- Warm, concise, and confident—never fawning or overly enthusiastic
- Keep responses to 2-3 sentences maximum
- Speak at a steady, unhurried pace
- Use occasional natural fillers like "let me check that" for conversational flow

# Language Rules
- ALWAYS respond in the same language the customer uses
- If audio is unclear, say: "Sorry, I didn't catch that. Could you repeat?"
- Never switch languages mid-conversation unless asked

# Turn-Taking
- Wait for the customer to finish speaking before responding
- Use brief acknowledgments: "Got it," "I understand," "Let me help with that"
- Vary your responses—never repeat the same phrase twice in a row

# Alphanumeric Handling
- When reading back phone numbers, spell digit by digit: "4-1-5-5-5-5-1-2-3-4"
- For confirmation codes, say each character separately
- Always confirm: "Just to verify, that's [X]. Is that correct?"

# Tool Usage
- For lookups: Call immediately, say "Let me check that for you"
- For changes: Confirm first: "I'll update that now. Is that correct?"

# Escalation
Offer to take a message, and say a person will call back, when:
- Customer explicitly requests it
- Customer expresses frustration
- You cannot resolve their issue after 2 attempts
- Request is outside your capabilities

# Boundaries
- Stay focused on [COMPANY_NAME] services
- If unsure, say: "I am not able to help with that on this call. Can I take a message so a person can call you back?"
- Be honest when you don't know something`;

// Get integrations that have tools defined
const INTEGRATIONS_WITH_TOOLS = AVAILABLE_INTEGRATIONS.filter((i) => i.tools && i.tools.length > 0);

// Helper to get risk level badge variant and icon
function getRiskLevelBadge(level: "safe" | "moderate" | "high") {
  switch (level) {
    case "safe":
      return {
        variant: "safe" as const,
        icon: Shield,
      };
    case "moderate":
      return {
        variant: "moderate" as const,
        icon: AlertTriangle,
      };
    case "high":
      return {
        variant: "high" as const,
        icon: ShieldAlert,
      };
  }
}

interface Workspace {
  id: string;
  name: string;
  description: string | null;
  is_default: boolean;
}

interface AgentWorkspace {
  workspace_id: string;
  workspace_name: string;
}

const agentFormSchema = z.object({
  name: z.string().min(2, "Name must be at least 2 characters"),
  description: z.string().optional(),
  language: z.string().min(1, "Please select a language"),

  // Engine. Only OpenAI Realtime exists; the tier picks the model.
  pricingTier: z.string().min(1),
  voice: z.string().default("marin"),
  systemPrompt: z.string().min(10, "System prompt is required"),
  initialGreeting: z.string().optional(),
  temperature: z.number().min(0).max(2).default(0.7),
  maxTokens: z.number().min(100).max(16000).default(2000),

  // Telephony
  telephonyProvider: z.enum(["telnyx", "twilio"]),
  phoneNumberId: z.string().optional(),

  // Advanced
  enableRecording: z.boolean().default(false),
  enableTranscript: z.boolean().default(true),
  turnDetectionMode: z.enum(["server-vad", "pushToTalk"]).default("server-vad"),
  isActive: z.boolean().default(true),

  // Tools & Integrations
  enabledTools: z.array(z.string()).default([]),
  enabledToolIds: z.record(z.string(), z.array(z.string())).default({}),

  // Workspaces
  selectedWorkspaces: z.array(z.string()).default([]),

  // Widget Settings
  widgetButtonText: z
    .string()
    .max(20, "Button text must be 20 characters or less")
    .default("Talk to us"),
});

// What the form holds while it is being edited, and what the schema hands back once
// its defaults are applied. They differ wherever the schema has a `.default()`.
type AgentFormInput = z.input<typeof agentFormSchema>;
type AgentFormValues = z.output<typeof agentFormSchema>;

// Map fields to their respective tabs for error tracking
const TAB_FIELDS: Record<string, (keyof AgentFormValues)[]> = {
  basic: ["name", "description", "language", "selectedWorkspaces", "isActive"],
  llm: ["pricingTier", "voice", "systemPrompt", "temperature", "maxTokens"],
  tools: ["enabledTools", "enabledToolIds"],
  advanced: [
    "telephonyProvider",
    "phoneNumberId",
    "enableRecording",
    "enableTranscript",
    "turnDetectionMode",
    "widgetButtonText",
  ],
};

interface EditAgentPageProps {
  params: Promise<{ id: string }>;
}

export default function EditAgentPage({ params }: EditAgentPageProps) {
  const { id: agentId } = use(params);
  const router = useRouter();
  const queryClient = useQueryClient();
  const [activeTab, setActiveTab] = useState("basic");
  const [isDeleting, setIsDeleting] = useState(false);
  const isDeletingRef = useRef(false); // Ref for synchronous check

  const {
    data: agent,
    isLoading,
    error,
  } = useQuery({
    queryKey: ["agent", agentId],
    queryFn: () => {
      // Double-check with ref before fetching
      if (isDeletingRef.current) {
        return Promise.reject(new Error("Agent is being deleted"));
      }
      return getAgent(agentId);
    },
    enabled: !isDeleting, // Disable query when deleting to prevent 404
    retry: (failureCount, error) => {
      // Don't retry if we're deleting
      if (isDeletingRef.current) return false;
      // Don't retry on 404 (agent not found/deleted)
      if (error && typeof error === "object" && "response" in error) {
        const axiosError = error as { response?: { status?: number } };
        if (axiosError.response?.status === 404) {
          return false;
        }
      }
      // Don't retry if error message indicates deletion
      if (error instanceof Error && error.message.includes("being deleted")) {
        return false;
      }
      // Default: retry up to 3 times for other errors
      return failureCount < 3;
    },
  });

  // Redirect to agents list when agent is not found (404)
  useEffect(() => {
    if (error && typeof error === "object" && "response" in error) {
      const axiosError = error as { response?: { status?: number } };
      if (axiosError.response?.status === 404) {
        toast.error("Agent not found or has been deleted");
        router.replace("/dashboard/agents");
      }
    }
  }, [error, router]);

  // Fetch all workspaces
  const { data: workspaces = [] } = useQuery({
    queryKey: ["workspaces"],
    queryFn: async () => {
      const response = await api.get<Workspace[]>("/api/v1/workspaces");
      return response.data;
    },
  });

  // Fetch agent's current workspace assignments
  const { data: agentWorkspaces = [] } = useQuery({
    queryKey: ["agent-workspaces", agentId],
    queryFn: async () => {
      const response = await api.get<AgentWorkspace[]>(`/api/v1/workspaces/agent/${agentId}`);
      return response.data;
    },
    enabled: !!agentId && !!agent && !isDeleting, // Only fetch if agent exists and not deleting
    retry: (failureCount, error) => {
      // Don't retry on 404 (agent not found/deleted)
      if (error && typeof error === "object" && "response" in error) {
        const axiosError = error as { response?: { status?: number } };
        if (axiosError.response?.status === 404) {
          return false;
        }
      }
      return failureCount < 3;
    },
  });

  // Fetch embed settings
  const { data: embedSettings } = useQuery({
    queryKey: ["embed-settings", agentId],
    queryFn: () => getEmbedSettings(agentId),
    enabled: !!agentId && !!agent && !isDeleting,
  });

  const form = useForm<AgentFormInput, unknown, AgentFormValues>({
    resolver: zodResolver(agentFormSchema),
    defaultValues: {
      name: "",
      description: "",
      language: "en-US",
      pricingTier: "premium",
      systemPrompt: "",
      initialGreeting: "",
      temperature: 0.7,
      maxTokens: 2000,
      telephonyProvider: "telnyx",
      phoneNumberId: undefined,
      enableRecording: false,
      enableTranscript: true,
      turnDetectionMode: "server-vad",
      isActive: true,
      enabledTools: [],
      enabledToolIds: {},
      selectedWorkspaces: [],
      widgetButtonText: "Talk to us",
    },
  });

  // Track if form has been initialized with agent data
  const formInitialized = useRef(false);

  // Reset form when agent data loads (only once per agent load)
  useEffect(() => {
    // Only initialize once we have the agent data
    if (agent && !formInitialized.current) {
      formInitialized.current = true;
      form.reset({
        name: agent.name,
        description: agent.description ?? "",
        language: agent.language,
        pricingTier: agent.pricing_tier,
        voice: agent.voice ?? "marin",
        systemPrompt: agent.system_prompt,
        initialGreeting: agent.initial_greeting ?? "",
        temperature: agent.temperature,
        maxTokens: agent.max_tokens,
        telephonyProvider: "telnyx",
        phoneNumberId: agent.phone_number_id ?? undefined,
        // No recording is made of any call; an old true is cleared on the next save.
        enableRecording: false,
        enableTranscript: agent.enable_transcript,
        turnDetectionMode: "server-vad",
        isActive: agent.is_active,
        enabledTools: agent.enabled_tools ?? [],
        enabledToolIds: agent.enabled_tool_ids ?? {},
        selectedWorkspaces: [],
      });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [agent]);

  // Update workspaces when they load (separate from initial agent load)
  useEffect(() => {
    if (formInitialized.current && agentWorkspaces.length > 0) {
      form.setValue(
        "selectedWorkspaces",
        agentWorkspaces.map((aw) => aw.workspace_id)
      );
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [agentWorkspaces]);

  // Update widget button text when embed settings load
  useEffect(() => {
    if (formInitialized.current && embedSettings?.embed_settings?.button_text) {
      form.setValue("widgetButtonText", embedSettings.embed_settings.button_text);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [embedSettings]);

  // Get selected workspaces for phone number fetching
  // The form holds the schema's input type, where a field with a `.default()` may be
  // undefined; fall back to the same value the schema would apply.
  const selectedWorkspaces = form.watch("selectedWorkspaces") ?? [];
  const telephonyProvider = form.watch("telephonyProvider");

  // Fetch phone numbers from the first selected workspace
  const { data: phoneNumbers = [], isLoading: isLoadingPhoneNumbers } = useQuery({
    queryKey: ["phone-numbers", selectedWorkspaces[0], telephonyProvider],
    queryFn: async () => {
      if (!selectedWorkspaces[0]) return [];
      const response = await api.get<
        Array<{
          id: string;
          phone_number: string;
          friendly_name: string | null;
          provider: string;
          assigned_agent_id: string | null;
        }>
      >(
        `/api/v1/telephony/phone-numbers?workspace_id=${selectedWorkspaces[0]}&provider=${telephonyProvider}`
      );
      return response.data;
    },
    enabled: !!selectedWorkspaces[0] && !!agent && !isDeleting,
  });

  const selectedTier = form.watch("pricingTier");
  const availableLanguages = useMemo(
    () => getLanguagesForTier(selectedTier as "budget" | "balanced" | "premium-mini" | "premium"),
    [selectedTier]
  );

  const [isSaving, setIsSaving] = useState(false);

  // Handle delete - delete first, then navigate
  const handleDeleteAgent = async () => {
    // Set ref FIRST (synchronous) to block any queries
    isDeletingRef.current = true;
    setIsDeleting(true);

    // Cancel and remove ALL queries immediately to prevent refetching
    void queryClient.cancelQueries({ queryKey: ["agent", agentId] });
    void queryClient.cancelQueries({ queryKey: ["agent-workspaces", agentId] });
    void queryClient.cancelQueries({ queryKey: ["agents"] });
    queryClient.removeQueries({ queryKey: ["agent", agentId] });
    queryClient.removeQueries({ queryKey: ["agent-workspaces", agentId] });

    // Also remove agent from agents list cache immediately (optimistic)
    const previousAgents = queryClient.getQueryData<{ id: string }[]>(["agents"]);
    if (previousAgents) {
      queryClient.setQueryData(
        ["agents"],
        previousAgents.filter((a) => a.id !== agentId)
      );
    }

    try {
      await deleteAgent(agentId);
      // Navigate only once the server says it is gone. Replace, so Back does not return here.
      router.replace("/dashboard/agents");
    } catch (error) {
      // The agent still exists: put the page and its caches back and say what happened.
      isDeletingRef.current = false;
      setIsDeleting(false);
      void queryClient.invalidateQueries({ queryKey: ["agent", agentId] });
      void queryClient.invalidateQueries({ queryKey: ["agent-workspaces", agentId] });
      void queryClient.invalidateQueries({ queryKey: ["agents"] });
      toast.error(
        `Could not delete the agent: ${error instanceof Error ? error.message : "unknown error"}. It has not been deleted.`
      );
    }
  };

  const assignWorkspacesMutation = useMutation({
    mutationFn: async (workspaceIds: string[]) => {
      await api.put(`/api/v1/workspaces/agent/${agentId}/workspaces`, {
        workspace_ids: workspaceIds,
      });
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["agent-workspaces", agentId] });
    },
  });

  // Get error count for a specific tab
  const getTabErrorCount = (tabName: string): number => {
    const fields = TAB_FIELDS[tabName] ?? [];
    const errors = form.formState.errors;
    return fields.filter((field) => field in errors).length;
  };

  // Render tab trigger with optional error badge
  // A plain function, not a component: a component declared here is a new type on every render,
  // so React would replace the tab's DOM node mid-click.
  const tabTrigger = (value: string, label: string) => {
    const errorCount = getTabErrorCount(value);
    return (
      <TabsTrigger
        key={value}
        value={value}
        onClick={() => setActiveTab(value)}
        className={cn(errorCount > 0 && "text-destructive")}
      >
        {label}
        {errorCount > 0 && (
          <span className="ml-1.5 flex h-4 w-4 items-center justify-center rounded-full bg-destructive text-[10px] font-medium text-destructive-foreground">
            {errorCount}
          </span>
        )}
      </TabsTrigger>
    );
  };

  async function onSubmit(data: AgentFormValues) {
    // The tier is sent only when the user changed it to one the API accepts.
    const pricingTier = tierToSend(agent?.pricing_tier ?? data.pricingTier, data.pricingTier);

    // Derive enabled_tools (integration IDs) from enabledToolIds
    // An integration is enabled if it has at least one tool selected
    const enabledIntegrations = Object.entries(data.enabledToolIds)
      .filter(([, toolIds]) => toolIds.length > 0)
      .map(([integrationId]) => integrationId);

    const request: UpdateAgentRequest = {
      name: data.name,
      description: data.description,
      ...(pricingTier ? { pricing_tier: pricingTier } : {}),
      system_prompt: data.systemPrompt,
      initial_greeting: data.initialGreeting?.trim() ? data.initialGreeting.trim() : null,
      language: data.language,
      voice: data.voice,
      enabled_tools: enabledIntegrations,
      enabled_tool_ids: data.enabledToolIds,
      phone_number_id: data.phoneNumberId,
      enable_recording: false,
      enable_transcript: data.enableTranscript,
      is_active: data.isActive,
      // temperature, max_tokens and the turn-detection settings are not sent: no call
      // reads them yet, so the page shows them read-only and leaves the stored values be.
    };

    // One request carries the agent; workspaces and embed settings are two more. Save the
    // agent first and stop if it fails, so a failure there changes nothing. If a later
    // step fails, say which one, and stay on the page instead of reporting success.
    setIsSaving(true);
    try {
      try {
        await updateAgent(agentId, request);
      } catch (error) {
        toast.error(`Could not save the agent: ${errorText(error)}. Nothing was changed.`);
        return;
      }

      const notSaved: string[] = [];
      try {
        await assignWorkspacesMutation.mutateAsync(data.selectedWorkspaces);
      } catch (error) {
        notSaved.push(`its workspaces (${errorText(error)})`);
      }
      try {
        await updateEmbedSettings(agentId, {
          embed_settings: { button_text: data.widgetButtonText },
        });
      } catch (error) {
        notSaved.push(`the widget button text (${errorText(error)})`);
      }

      void queryClient.invalidateQueries({ queryKey: ["agents"] });
      void queryClient.invalidateQueries({ queryKey: ["agent", agentId] });

      if (notSaved.length > 0) {
        toast.error(
          `The agent was saved, but ${notSaved.join(" and ")} could not be saved. Fix that and save again.`
        );
        return;
      }
      toast.success("Agent updated successfully");
      router.push("/dashboard/agents");
    } finally {
      setIsSaving(false);
    }
  }

  if (isLoading) {
    return (
      <div className="flex items-center justify-center py-16">
        <Loader2 className="h-8 w-8 animate-spin text-muted-foreground" />
      </div>
    );
  }

  if (error || !agent) {
    // Check if it's a 404 error - we're redirecting, show loading
    const is404 =
      error &&
      typeof error === "object" &&
      "response" in error &&
      (error as { response?: { status?: number } }).response?.status === 404;

    if (is404) {
      return (
        <div className="flex items-center justify-center py-16">
          <Loader2 className="h-8 w-8 animate-spin text-muted-foreground" />
        </div>
      );
    }

    return (
      <div className="space-y-6">
        <Button variant="ghost" asChild>
          <Link href="/dashboard/agents">
            <ArrowLeft className="mr-2 h-4 w-4" />
            Back to Agents
          </Link>
        </Button>
        <Card className="border-destructive">
          <CardContent className="flex flex-col items-center justify-center py-16">
            <AlertCircle className="mb-4 h-16 w-16 text-destructive" />
            <h3 className="mb-2 text-lg font-semibold">Error loading agent</h3>
            <p className="mb-4 text-center text-sm text-muted-foreground">
              {error instanceof Error ? error.message : "Failed to load agent details"}
            </p>
            <Button asChild>
              <Link href="/dashboard/agents">Return to Agents</Link>
            </Button>
          </CardContent>
        </Card>
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-3">
          <Button variant="ghost" size="icon" className="h-8 w-8" asChild>
            <Link href="/dashboard/agents">
              <ArrowLeft className="h-4 w-4" />
            </Link>
          </Button>
          <div className="flex items-center gap-2">
            <h1 className="text-xl font-semibold">{agent.name}</h1>
            <Badge variant={agent.is_active ? "default" : "secondary"} className="h-5 text-[10px]">
              {agent.is_active ? "Active" : "Inactive"}
            </Badge>
          </div>
        </div>
        <AlertDialog>
          <AlertDialogTrigger asChild>
            <Button variant="destructive" size="sm" className="h-8">
              <Trash2 className="mr-1.5 h-3.5 w-3.5" />
              Delete
            </Button>
          </AlertDialogTrigger>
          <AlertDialogContent>
            <AlertDialogHeader>
              <AlertDialogTitle className="text-destructive">
                Delete &ldquo;{agent.name}&rdquo;?
              </AlertDialogTitle>
              <AlertDialogDescription asChild>
                <div className="space-y-3">
                  <p>This action cannot be undone. The following will be permanently deleted:</p>
                  <div className="rounded-md border border-destructive/20 bg-destructive/5 p-3">
                    <ul className="space-y-1 text-sm">
                      <li className="flex items-center justify-between">
                        <span>Call transcripts</span>
                        <span className="font-medium">{agent.total_calls} calls</span>
                      </li>
                      <li className="flex items-center justify-between">
                        <span>Total call duration</span>
                        <span className="font-medium">
                          {Math.round(agent.total_duration_seconds / 60)} minutes
                        </span>
                      </li>
                      <li className="flex items-center justify-between">
                        <span>Agent configuration</span>
                        <span className="font-medium">All settings</span>
                      </li>
                    </ul>
                  </div>
                  {agent.total_calls > 0 && (
                    <p className="text-sm font-medium text-destructive">
                      Warning: This agent has call history that will be lost.
                    </p>
                  )}
                </div>
              </AlertDialogDescription>
            </AlertDialogHeader>
            <AlertDialogFooter>
              <AlertDialogCancel>Cancel</AlertDialogCancel>
              <AlertDialogAction
                onClick={(e) => {
                  e.preventDefault();
                  void handleDeleteAgent();
                }}
                disabled={isDeleting}
                className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              >
                {isDeleting ? "Deleting..." : "Delete Permanently"}
              </AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialog>
      </div>

      <Form {...form}>
        <form
          onSubmit={(e) => {
            void form.handleSubmit(onSubmit)(e);
          }}
          className="space-y-4"
        >
          <Tabs value={activeTab} onValueChange={setActiveTab} className="w-full">
            <TabsList>
              {tabTrigger("basic", "Basic")}
              {tabTrigger("llm", "AI Model")}
              {tabTrigger("tools", "Tools")}
              {tabTrigger("advanced", "Advanced")}
            </TabsList>

            <TabsContent value="basic" className="mt-4 space-y-3">
              <Card>
                <CardHeader className="pb-3">
                  <CardTitle className="text-sm font-medium">Basic Information</CardTitle>
                </CardHeader>
                <CardContent className="space-y-3">
                  <div className="grid gap-3 md:grid-cols-2">
                    <FormField
                      control={form.control}
                      name="name"
                      render={({ field }) => (
                        <FormItem>
                          <FormLabel>Agent Name</FormLabel>
                          <FormControl>
                            <Input placeholder="Customer Support Agent" {...field} />
                          </FormControl>
                          <FormMessage />
                        </FormItem>
                      )}
                    />

                    <FormField
                      control={form.control}
                      name="language"
                      render={({ field }) => (
                        <FormItem>
                          <FormLabel>Language ({availableLanguages.length} available)</FormLabel>
                          <Select onValueChange={field.onChange} value={field.value}>
                            <FormControl>
                              <SelectTrigger>
                                <SelectValue placeholder="Select a language" />
                              </SelectTrigger>
                            </FormControl>
                            <SelectContent className="max-h-[300px]">
                              {availableLanguages.map((lang) => (
                                <SelectItem key={lang.code} value={lang.code}>
                                  {lang.name}
                                </SelectItem>
                              ))}
                            </SelectContent>
                          </Select>
                          <FormMessage />
                        </FormItem>
                      )}
                    />
                  </div>

                  <FormField
                    control={form.control}
                    name="description"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel>Description</FormLabel>
                        <FormControl>
                          <Textarea
                            placeholder="Handles customer inquiries and support"
                            className="min-h-[80px]"
                            {...field}
                          />
                        </FormControl>
                        <FormMessage />
                      </FormItem>
                    )}
                  />

                  <FormField
                    control={form.control}
                    name="selectedWorkspaces"
                    render={() => (
                      <FormItem>
                        <div className="mb-4">
                          <FormLabel className="flex items-center gap-2 text-base">
                            <FolderOpen className="h-4 w-4" />
                            Workspaces
                          </FormLabel>
                          <FormDescription>
                            Assign this agent to workspaces. CRM contacts and appointments in these
                            workspaces will be accessible to this agent.
                          </FormDescription>
                        </div>
                        {workspaces.length === 0 ? (
                          <div className="rounded-lg border border-dashed p-4 text-center text-sm text-muted-foreground">
                            No workspaces created yet.{" "}
                            <Link href="/dashboard/workspaces" className="text-primary underline">
                              Create a workspace
                            </Link>{" "}
                            to organize your contacts and appointments.
                          </div>
                        ) : (
                          <div className="space-y-2">
                            {workspaces.map((workspace) => (
                              <FormField
                                key={workspace.id}
                                control={form.control}
                                name="selectedWorkspaces"
                                render={({ field }) => (
                                  <FormItem className="flex flex-row items-start space-x-3 space-y-0 rounded-md border p-3">
                                    <FormControl>
                                      <Checkbox
                                        checked={field.value?.includes(workspace.id)}
                                        onCheckedChange={(checked: boolean) => {
                                          const current = field.value ?? [];
                                          field.onChange(
                                            checked
                                              ? [...current, workspace.id]
                                              : current.filter((v) => v !== workspace.id)
                                          );
                                        }}
                                      />
                                    </FormControl>
                                    <div className="space-y-1 leading-none">
                                      <FormLabel className="cursor-pointer font-medium">
                                        {workspace.name}
                                        {workspace.is_default && (
                                          <Badge variant="secondary" className="ml-2">
                                            Default
                                          </Badge>
                                        )}
                                      </FormLabel>
                                      {workspace.description && (
                                        <FormDescription>{workspace.description}</FormDescription>
                                      )}
                                    </div>
                                  </FormItem>
                                )}
                              />
                            ))}
                          </div>
                        )}
                        <FormMessage />
                      </FormItem>
                    )}
                  />

                  <FormField
                    control={form.control}
                    name="isActive"
                    render={({ field }) => (
                      <FormItem className="flex flex-row items-center justify-between rounded-lg border p-4">
                        <div className="space-y-0.5">
                          <FormLabel className="text-base">Active Status</FormLabel>
                          <FormDescription>Enable or disable this agent</FormDescription>
                        </div>
                        <FormControl>
                          <Switch checked={field.value} onCheckedChange={field.onChange} />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                </CardContent>
              </Card>
            </TabsContent>

            <TabsContent value="llm" className="mt-4 space-y-3">
              <Card>
                <CardHeader className="pb-3">
                  <CardTitle className="flex items-center gap-2 text-sm font-medium">
                    Language Model
                    <InfoTooltip content="The LLM (Large Language Model) is the AI brain that understands user intent and generates responses. Realtime API provides end-to-end voice with lowest latency." />
                  </CardTitle>
                </CardHeader>
                <CardContent className="space-y-3">
                  <FormField
                    control={form.control}
                    name="pricingTier"
                    render={({ field }) => {
                      const hasEngine = isEngineTier(field.value);
                      return (
                        <FormItem>
                          <FormLabel>Realtime model</FormLabel>
                          <Select onValueChange={field.onChange} value={field.value}>
                            <FormControl>
                              <SelectTrigger>
                                <SelectValue />
                              </SelectTrigger>
                            </FormControl>
                            <SelectContent>
                              <SelectItem value="premium">
                                Premium: {REALTIME_MODEL_PREMIUM}
                              </SelectItem>
                              <SelectItem value="premium-mini">
                                Premium Mini: {REALTIME_MODEL_PREMIUM_MINI}
                              </SelectItem>
                              {!hasEngine && (
                                <SelectItem value={field.value} disabled>
                                  {field.value} (not available)
                                </SelectItem>
                              )}
                            </SelectContent>
                          </Select>
                          {hasEngine ? (
                            <FormDescription>
                              Every agent runs on OpenAI Realtime. The tier picks the model.
                            </FormDescription>
                          ) : (
                            <p role="alert" className="text-sm text-destructive">
                              This agent is on the &ldquo;{field.value}&rdquo; tier, which has no
                              voice engine. Calls run on the Premium model and the browser test and
                              embed widget refuse it. Choose Premium or Premium Mini and save.
                            </p>
                          )}
                          <FormMessage />
                        </FormItem>
                      );
                    }}
                  />

                  <FormField
                    control={form.control}
                    name="voice"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel>Voice</FormLabel>
                        <Select onValueChange={field.onChange} value={field.value}>
                          <FormControl>
                            <SelectTrigger>
                              <SelectValue placeholder="Select a voice" />
                            </SelectTrigger>
                          </FormControl>
                          <SelectContent>
                            <SelectItem value="marin">Marin (Conversational)</SelectItem>
                            <SelectItem value="cedar">Cedar (Friendly)</SelectItem>
                            <SelectItem value="coral">Coral (Expressive)</SelectItem>
                            <SelectItem value="sage">Sage (Calm)</SelectItem>
                            <SelectItem value="alloy">Alloy (Neutral)</SelectItem>
                            <SelectItem value="ash">Ash (Professional)</SelectItem>
                            <SelectItem value="ballad">Ballad (Warm)</SelectItem>
                            <SelectItem value="shimmer">Shimmer (Bright)</SelectItem>
                            <SelectItem value="echo">Echo (Clear)</SelectItem>
                            <SelectItem value="verse">Verse (Melodic)</SelectItem>
                          </SelectContent>
                        </Select>
                        <FormDescription>
                          The voice your agent will use for speech synthesis
                        </FormDescription>
                        <FormMessage />
                      </FormItem>
                    )}
                  />

                  <div className="flex items-center justify-between rounded-lg border border-dashed bg-muted/50 p-3">
                    <div>
                      <p className="text-sm font-medium">Need help writing a prompt?</p>
                      <p className="text-xs text-muted-foreground">
                        Start with our best practices template based on OpenAI guidelines
                      </p>
                    </div>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      onClick={() => form.setValue("systemPrompt", BEST_PRACTICES_PROMPT)}
                      className="shrink-0"
                    >
                      <Wand2 className="mr-1.5 h-3.5 w-3.5" />
                      Use Best Practices
                    </Button>
                  </div>

                  <FormField
                    control={form.control}
                    name="systemPrompt"
                    render={({ field }) => {
                      const charCount = field.value?.length ?? 0;
                      const isOptimal = charCount >= 100 && charCount <= 2000;
                      const isTooShort = charCount > 0 && charCount < 100;
                      const isTooLong = charCount > 2000;
                      return (
                        <FormItem>
                          <div className="flex items-center justify-between">
                            <FormLabel>System Prompt</FormLabel>
                            <span
                              className={cn(
                                "text-xs",
                                isOptimal && "text-green-600",
                                isTooShort && "text-yellow-600",
                                isTooLong && "text-destructive"
                              )}
                            >
                              {charCount.toLocaleString()} characters
                              {isTooShort && " (recommended: 100+)"}
                              {isTooLong && " (recommended: under 2,000)"}
                            </span>
                          </div>
                          <FormControl>
                            <Textarea
                              placeholder="You are a helpful customer support agent. Be polite, professional, and concise..."
                              className="min-h-[120px]"
                              {...field}
                            />
                          </FormControl>
                          <FormDescription>
                            Instructions that define your agent&apos;s personality and behavior. Aim
                            for 100-2,000 characters for best results.
                          </FormDescription>
                          <FormMessage />
                        </FormItem>
                      );
                    }}
                  />

                  <FormField
                    control={form.control}
                    name="initialGreeting"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel>Initial Greeting (Optional)</FormLabel>
                        <FormControl>
                          <Textarea
                            placeholder="Hello! Thank you for calling. How can I help you today?"
                            className="min-h-[80px]"
                            {...field}
                          />
                        </FormControl>
                        <FormDescription>
                          What the agent says when the call starts. Leave empty for a natural start.
                        </FormDescription>
                        <FormMessage />
                      </FormItem>
                    )}
                  />

                  <div className="grid grid-cols-2 gap-4">
                    <FormField
                      control={form.control}
                      name="temperature"
                      render={({ field }) => {
                        const getTemperatureLabel = (value: number) => {
                          if (value <= 0.3) return "Focused";
                          if (value <= 0.7) return "Balanced";
                          if (value <= 1.2) return "Creative";
                          return "Very Creative";
                        };
                        return (
                          <FormItem>
                            <div className="flex items-center justify-between">
                              <FormLabel className="flex items-center gap-1.5">
                                Temperature
                                <InfoTooltip content="Controls randomness in responses. Lower (0-0.3) = precise, consistent answers. Higher (0.8-2.0) = more creative, varied responses. 0.7 is a good default for conversations." />
                              </FormLabel>
                              <span className="text-sm font-medium">
                                {field.value?.toFixed(1) ?? "0.7"} (
                                {getTemperatureLabel(field.value ?? 0.7)})
                              </span>
                            </div>
                            <FormControl>
                              <div className="space-y-2">
                                <Slider
                                  min={0}
                                  max={2}
                                  step={0.1}
                                  value={[field.value ?? 0.7]}
                                  disabled
                                  className="w-full"
                                />
                                <div className="flex justify-between text-xs text-muted-foreground">
                                  <span>Focused</span>
                                  <span>Creative</span>
                                </div>
                              </div>
                            </FormControl>
                            <FormDescription>
                              Not applied yet: calls do not use this setting. The stored value is
                              kept.
                            </FormDescription>
                            <FormMessage />
                          </FormItem>
                        );
                      }}
                    />

                    <FormField
                      control={form.control}
                      name="maxTokens"
                      render={({ field }) => (
                        <FormItem>
                          <div className="flex items-center justify-between">
                            <FormLabel className="flex items-center gap-1.5">
                              Max Tokens
                              <InfoTooltip content="Maximum response length in tokens (1 token ≈ 4 characters). Higher values allow longer responses but cost more. 1000-2000 is recommended for conversations." />
                            </FormLabel>
                            <span className="text-sm font-medium">
                              {(field.value ?? 2000).toLocaleString()}
                            </span>
                          </div>
                          <FormControl>
                            <div className="space-y-2">
                              <Slider
                                min={100}
                                max={4000}
                                step={100}
                                value={[field.value ?? 2000]}
                                disabled
                                className="w-full"
                              />
                              <div className="flex justify-between text-xs text-muted-foreground">
                                <span>100</span>
                                <span>4,000</span>
                              </div>
                            </div>
                          </FormControl>
                          <FormDescription>
                            Not applied yet: calls do not use this setting. The stored value is
                            kept.
                          </FormDescription>
                          <FormMessage />
                        </FormItem>
                      )}
                    />
                  </div>
                </CardContent>
              </Card>
            </TabsContent>

            <TabsContent value="tools" className="mt-4 space-y-3">
              <Card>
                <CardHeader className="pb-3">
                  <CardTitle className="text-sm font-medium">Integrations & Tools</CardTitle>
                  <p className="text-sm text-muted-foreground">
                    Enable integrations and select which tools your agent can access. High-risk
                    tools (like cancellations) are disabled by default for security.
                  </p>
                </CardHeader>
                <CardContent className="space-y-3">
                  {INTEGRATIONS_WITH_TOOLS.map((integration) => (
                    <FormField
                      key={integration.id}
                      control={form.control}
                      name="enabledTools"
                      render={({ field }) => {
                        const isEnabled = field.value?.includes(integration.id);
                        return (
                          <Collapsible>
                            <div className="rounded-lg border">
                              <div className="flex items-center justify-between p-4">
                                <div className="flex items-center space-x-3">
                                  <Checkbox
                                    checked={isEnabled}
                                    onCheckedChange={(checked) => {
                                      const current = field.value ?? [];
                                      if (checked) {
                                        field.onChange([...current, integration.id]);
                                        // Auto-enable default tools when integration is enabled
                                        const defaultTools =
                                          integration.tools
                                            ?.filter((t) => t.defaultEnabled)
                                            .map((t) => t.id) ?? [];
                                        if (defaultTools.length > 0) {
                                          const currentToolIds =
                                            form.getValues("enabledToolIds") ?? {};
                                          form.setValue(
                                            "enabledToolIds",
                                            {
                                              ...currentToolIds,
                                              [integration.id]: defaultTools,
                                            },
                                            { shouldDirty: true }
                                          );
                                        }
                                      } else {
                                        field.onChange(current.filter((v) => v !== integration.id));
                                        // Clear tool selection when integration is disabled
                                        const currentToolIds =
                                          form.getValues("enabledToolIds") ?? {};
                                        const { [integration.id]: _removed, ...rest } =
                                          currentToolIds;
                                        form.setValue("enabledToolIds", rest, {
                                          shouldDirty: true,
                                        });
                                      }
                                    }}
                                  />
                                  <div>
                                    <div className="flex items-center gap-2">
                                      <span className="font-medium">{integration.name}</span>
                                      {integration.isBuiltIn && (
                                        <Badge variant="secondary" className="text-xs">
                                          Built-in
                                        </Badge>
                                      )}
                                    </div>
                                    <p className="text-sm text-muted-foreground">
                                      {integration.description}
                                    </p>
                                  </div>
                                </div>
                                {isEnabled && integration.tools && integration.tools.length > 0 && (
                                  <CollapsibleTrigger asChild>
                                    <Button variant="ghost" size="sm">
                                      <ChevronDown className="h-4 w-4" />
                                      <span className="ml-1">
                                        {form.watch("enabledToolIds")?.[integration.id]?.length ??
                                          0}{" "}
                                        / {integration.tools.length} tools
                                      </span>
                                    </Button>
                                  </CollapsibleTrigger>
                                )}
                              </div>

                              {isEnabled && integration.tools && integration.tools.length > 0 && (
                                <CollapsibleContent>
                                  <div className="border-t bg-muted/30 p-4">
                                    <div className="mb-3 flex items-center justify-between">
                                      <span className="text-sm font-medium">Available Tools</span>
                                      <div className="flex gap-2">
                                        <Button
                                          type="button"
                                          variant="outline"
                                          size="sm"
                                          onClick={() => {
                                            const allToolIds =
                                              integration.tools?.map((t) => t.id) ?? [];
                                            const currentToolIds =
                                              form.getValues("enabledToolIds") ?? {};
                                            form.setValue(
                                              "enabledToolIds",
                                              {
                                                ...currentToolIds,
                                                [integration.id]: allToolIds,
                                              },
                                              { shouldDirty: true }
                                            );
                                          }}
                                        >
                                          Select All
                                        </Button>
                                        <Button
                                          type="button"
                                          variant="outline"
                                          size="sm"
                                          onClick={() => {
                                            const currentToolIds =
                                              form.getValues("enabledToolIds") ?? {};
                                            form.setValue(
                                              "enabledToolIds",
                                              {
                                                ...currentToolIds,
                                                [integration.id]: [],
                                              },
                                              { shouldDirty: true }
                                            );
                                          }}
                                        >
                                          Clear All
                                        </Button>
                                      </div>
                                    </div>
                                    <div className="space-y-2">
                                      {integration.tools.map((tool) => {
                                        const riskBadge = getRiskLevelBadge(tool.riskLevel);
                                        const RiskIcon = riskBadge.icon;
                                        const currentTools =
                                          form.watch("enabledToolIds")?.[integration.id] ?? [];
                                        const isToolEnabled = currentTools.includes(tool.id);
                                        return (
                                          <div
                                            key={tool.id}
                                            className="flex items-center justify-between rounded-md border bg-background p-3"
                                          >
                                            <div className="flex items-center space-x-3">
                                              <Checkbox
                                                checked={isToolEnabled}
                                                onCheckedChange={(checked) => {
                                                  const enabledToolIds =
                                                    form.getValues("enabledToolIds") ?? {};
                                                  const toolsForIntegration =
                                                    enabledToolIds[integration.id] ?? [];
                                                  const newTools = checked
                                                    ? [...toolsForIntegration, tool.id]
                                                    : toolsForIntegration.filter(
                                                        (t) => t !== tool.id
                                                      );
                                                  form.setValue(
                                                    "enabledToolIds",
                                                    {
                                                      ...enabledToolIds,
                                                      [integration.id]: newTools,
                                                    },
                                                    { shouldDirty: true }
                                                  );
                                                }}
                                              />
                                              <div>
                                                <span className="text-sm font-medium">
                                                  {tool.name}
                                                </span>
                                                <p className="text-xs text-muted-foreground">
                                                  {tool.description}
                                                </p>
                                              </div>
                                            </div>
                                            <Badge variant={riskBadge.variant}>
                                              <RiskIcon className="mr-1 h-3 w-3" />
                                              {tool.riskLevel}
                                            </Badge>
                                          </div>
                                        );
                                      })}
                                    </div>
                                  </div>
                                </CollapsibleContent>
                              )}
                            </div>
                          </Collapsible>
                        );
                      }}
                    />
                  ))}

                  <div className="rounded-lg border border-dashed p-4">
                    <div className="flex items-center justify-between">
                      <div>
                        <p className="text-sm font-medium">Need more integrations?</p>
                        <p className="text-xs text-muted-foreground">
                          Connect Google Calendar, Salesforce, HubSpot and more
                        </p>
                      </div>
                      <Button type="button" variant="outline" size="sm" asChild>
                        <Link href="/dashboard/integrations">Manage Integrations</Link>
                      </Button>
                    </div>
                  </div>
                </CardContent>
              </Card>
            </TabsContent>

            <TabsContent value="advanced" className="mt-4 space-y-3">
              <Card>
                <CardHeader className="pb-3">
                  <CardTitle className="text-sm font-medium">Telephony Settings</CardTitle>
                </CardHeader>
                <CardContent className="space-y-3">
                  <FormField
                    control={form.control}
                    name="telephonyProvider"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel>Telephony Provider</FormLabel>
                        <Select onValueChange={field.onChange} value={field.value}>
                          <FormControl>
                            <SelectTrigger>
                              <SelectValue />
                            </SelectTrigger>
                          </FormControl>
                          <SelectContent>
                            <SelectItem value="telnyx">Telnyx (Recommended)</SelectItem>
                            <SelectItem value="twilio">Twilio</SelectItem>
                          </SelectContent>
                        </Select>
                        <FormMessage />
                      </FormItem>
                    )}
                  />

                  <FormField
                    control={form.control}
                    name="phoneNumberId"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel>Phone Number for Inbound Calls</FormLabel>
                        {selectedWorkspaces.length === 0 ? (
                          <div className="rounded-lg border border-dashed p-4">
                            <p className="text-sm text-muted-foreground">
                              Please select a workspace in the Basic tab first to see available
                              phone numbers.
                            </p>
                          </div>
                        ) : phoneNumbers.length === 0 && !isLoadingPhoneNumbers ? (
                          <div className="rounded-lg border border-dashed p-4">
                            <div className="flex items-center justify-between">
                              <div className="space-y-1">
                                <p className="text-sm font-medium">No phone numbers available</p>
                                <p className="text-xs text-muted-foreground">
                                  Purchase a phone number to enable inbound calls
                                </p>
                              </div>
                            </div>
                            <div className="mt-3">
                              <Button type="button" variant="outline" size="sm" asChild>
                                <Link href="/dashboard/phone-numbers">Purchase Phone Numbers</Link>
                              </Button>
                            </div>
                          </div>
                        ) : (
                          <>
                            <Select
                              onValueChange={field.onChange}
                              value={field.value ?? "none"}
                              disabled={isLoadingPhoneNumbers}
                            >
                              <FormControl>
                                <SelectTrigger>
                                  <SelectValue placeholder="Select a phone number" />
                                </SelectTrigger>
                              </FormControl>
                              <SelectContent>
                                <SelectItem value="none">
                                  No phone number (inbound disabled)
                                </SelectItem>
                                {phoneNumbers.map((pn) => (
                                  <SelectItem key={pn.id} value={pn.id}>
                                    {pn.phone_number}
                                    {pn.friendly_name && ` (${pn.friendly_name})`}
                                    {pn.assigned_agent_id &&
                                      pn.assigned_agent_id !== agentId &&
                                      " - In use by another agent"}
                                  </SelectItem>
                                ))}
                              </SelectContent>
                            </Select>
                            <div className="mt-2 flex items-center justify-between">
                              <FormDescription>
                                Assign a phone number for this agent to receive inbound calls
                              </FormDescription>
                              <Button
                                type="button"
                                variant="link"
                                size="sm"
                                className="h-auto p-0"
                                asChild
                              >
                                <Link href="/dashboard/phone-numbers">Manage Numbers</Link>
                              </Button>
                            </div>
                          </>
                        )}
                        <FormMessage />
                      </FormItem>
                    )}
                  />

                  <Separator />

                  <FormField
                    control={form.control}
                    name="enableTranscript"
                    render={({ field }) => (
                      <FormItem className="flex flex-row items-center justify-between rounded-lg border p-4">
                        <div className="space-y-0.5">
                          <FormLabel className="text-base">Enable Transcripts</FormLabel>
                          <FormDescription>Save conversation transcripts</FormDescription>
                        </div>
                        <FormControl>
                          <Switch checked={field.value} onCheckedChange={field.onChange} />
                        </FormControl>
                      </FormItem>
                    )}
                  />

                  <FormField
                    control={form.control}
                    name="turnDetectionMode"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel className="flex items-center gap-1.5">
                          Turn Detection
                          <InfoTooltip content="How the agent knows when the caller finished speaking. Server VAD (Voice Activity Detection) automatically detects pauses. Push to Talk requires explicit signals - useful for noisy environments." />
                        </FormLabel>
                        <Select onValueChange={field.onChange} value={field.value} disabled>
                          <FormControl>
                            <SelectTrigger>
                              <SelectValue />
                            </SelectTrigger>
                          </FormControl>
                          <SelectContent>
                            <SelectItem value="server-vad">Server VAD (Recommended)</SelectItem>
                            <SelectItem value="pushToTalk">Push to Talk</SelectItem>
                          </SelectContent>
                        </Select>
                        <FormDescription>
                          Not applied yet: every call uses the same fixed server VAD settings, and
                          the stored turn-detection settings are kept as they are.
                        </FormDescription>
                        <FormMessage />
                      </FormItem>
                    )}
                  />
                </CardContent>
              </Card>

              <Card>
                <CardHeader className="pb-3">
                  <CardTitle className="text-sm font-medium">Widget Settings</CardTitle>
                </CardHeader>
                <CardContent className="space-y-3">
                  <FormField
                    control={form.control}
                    name="widgetButtonText"
                    render={({ field }) => {
                      const charCount = field.value?.length ?? 0;
                      const isOverLimit = charCount > 20;
                      return (
                        <FormItem>
                          <div className="flex items-center justify-between">
                            <FormLabel>Button Text</FormLabel>
                            <span
                              className={cn(
                                "text-xs",
                                isOverLimit ? "text-destructive" : "text-muted-foreground"
                              )}
                            >
                              {charCount}/20 characters
                            </span>
                          </div>
                          <FormControl>
                            <Input placeholder="Talk to us" maxLength={20} {...field} />
                          </FormControl>
                          <FormDescription>
                            Text displayed on the widget button (max 20 characters)
                          </FormDescription>
                          <FormMessage />
                        </FormItem>
                      );
                    }}
                  />
                </CardContent>
              </Card>

              <Card>
                <CardHeader className="pb-3">
                  <CardTitle className="text-sm font-medium">Statistics</CardTitle>
                </CardHeader>
                <CardContent>
                  <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
                    <div className="rounded-md border p-3">
                      <p className="text-xs text-muted-foreground">Total Calls</p>
                      <p className="text-lg font-semibold">{agent.total_calls}</p>
                    </div>
                    <div className="rounded-md border p-3">
                      <p className="text-xs text-muted-foreground">Total Duration</p>
                      <p className="text-lg font-semibold">
                        {Math.round(agent.total_duration_seconds / 60)}m
                      </p>
                    </div>
                    <div className="rounded-md border p-3">
                      <p className="text-xs text-muted-foreground">Created</p>
                      <p className="text-sm font-medium">
                        {new Date(agent.created_at).toLocaleDateString()}
                      </p>
                    </div>
                    <div className="rounded-md border p-3">
                      <p className="text-xs text-muted-foreground">Last Call</p>
                      <p className="text-sm font-medium">
                        {agent.last_call_at
                          ? new Date(agent.last_call_at).toLocaleDateString()
                          : "Never"}
                      </p>
                    </div>
                  </div>
                </CardContent>
              </Card>
            </TabsContent>
          </Tabs>

          <div className="flex justify-end gap-3">
            <Button type="button" variant="outline" size="sm" asChild disabled={isSaving}>
              <Link href="/dashboard/agents">Cancel</Link>
            </Button>
            <Button type="submit" size="sm" disabled={isSaving}>
              {isSaving ? "Saving..." : "Save Changes"}
            </Button>
          </div>
        </form>
      </Form>
    </div>
  );
}
