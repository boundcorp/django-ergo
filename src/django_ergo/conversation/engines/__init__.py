"""Engine implementations."""

ENGINE_REGISTRY = {
    ("claude", "api"): "django_ergo.conversation.engines.claude_api.ClaudeAPIEngine",
    ("claude", "cli"): "django_ergo.conversation.engines.claude_code.ClaudeCodeEngine",
    ("openai", "api"): "django_ergo.conversation.engines.openai_api.OpenAIAPIEngine",
    ("openai", "cli"): "django_ergo.conversation.engines.codex_cli.CodexCLIEngine",
    ("google", "api"): "django_ergo.conversation.engines.google_api.GoogleAPIEngine",
    # agy runs whole turns; never a model backend (docs/agy-delegate-engine.md).
    (
        "antigravity",
        "delegate",
    ): "django_ergo.conversation.engines.agy_delegate.AgyDelegateEngine",
    # Private pools only (bots.providers private_pools); it refuses to send
    # without a grant (conversation.inference_policy).
    (
        "fireworks",
        "api",
    ): "django_ergo.conversation.engines.fireworks_api.FireworksAPIEngine",
    # Metered pool routes on Fireworks; strictly requires a MeteredGuard.
    (
        "fireworks_metered",
        "api",
    ): "django_ergo.conversation.engines.fireworks_metered.FireworksMeteredEngine",
}
