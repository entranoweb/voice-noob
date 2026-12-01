"""Trace readers: one module per engine whose tool calls can be read back.

Everything engine-specific about *reading what the agent did* lives here.
Readers: ``elevenlabs``, ``retell``, ``vapi``, ``synthiq`` (which can only say why it cannot
grade). See ``caller/docs/ADAPTERS.md``.
"""
