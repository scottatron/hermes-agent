"""Capability-gated platform action facade for plugins (#64176, action half).

Every verb returns a structured result dict — ``{"ok": True, ...}`` on success, ``{"ok": False,
"error": <code>, "detail": <str>}`` on failure — and never raises into hook dispatch.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

logger = logging.getLogger(__name__)

ACTIONS_CONTRACT_VERSION = 2  # v1 remains source-compatible; v2 adds source-bound Slack reactions.

CAPABILITY_ID = "gateway.platform_actions"


def _err(code: str, detail: str = "") -> dict[str, Any]:
    result: dict[str, Any] = {"ok": False, "error": code}
    if detail:
        result["detail"] = detail
    return result


def _ok(**fields: Any) -> dict[str, Any]:
    return {"ok": True, **fields}


def _turn_message_thread(platform: str, required: dict[str, Any]) -> str:
    """The bound turn's thread when *required* names that turn's own message. A reaction carries no
    thread, so without this a topic-pinned satellite could not react to the message it is answering:
    the thread-less chat is the chat's top level, which its route does not cover (#147602)."""
    from gateway.session_context import get_session_env

    if (required.get("message_id") != get_session_env("HERMES_SESSION_MESSAGE_ID")
            or required.get("chat_id") != get_session_env("HERMES_SESSION_CHAT_ID")
            or str(platform).strip().lower() != get_session_env("HERMES_SESSION_PLATFORM")):
        return ""
    return get_session_env("HERMES_SESSION_THREAD_ID")


# -- per-platform verb implementations (adapter, *args) -> result ------------


async def _telegram_add_reaction(adapter, chat_id, message_id, emoji):
    if await adapter._set_reaction(chat_id, message_id, emoji):
        return _ok(action="add_reaction")
    return _err("action_failed", "telegram set_message_reaction failed")


async def _discord_add_reaction(adapter: Any, chat_id: str, message_id: str, emoji: str) -> dict[str, Any]:
    client = getattr(adapter, "_client", None)
    if client is None:
        return _err("adapter_disconnected", "discord client unavailable")
    try:
        channel_id = int(str(chat_id))
        msg_id = int(str(message_id))
    except (TypeError, ValueError):
        return _err("invalid_argument", "discord ids must be numeric")
    channel = client.get_channel(channel_id)
    if channel is None:
        channel = await client.fetch_channel(channel_id)
    message = await channel.fetch_message(msg_id)
    await message.add_reaction(emoji)
    return _ok(action="add_reaction")


async def _slack_add_reaction(adapter: Any, chat_id: str, message_id: str, emoji: str,
                              source: dict[str, Any]) -> dict[str, Any]:
    """React through the workspace client selected by the validated source."""
    workspace = source["scope_id"]
    clients = getattr(adapter, "_team_clients", None)
    # Never use _get_client here: its unknown-workspace fallback is the primary team.
    client = clients.get(workspace) if isinstance(clients, dict) else None
    if client is None:
        return _err("adapter_not_registered", "Slack workspace client unavailable")
    try:
        await client.reactions_add(channel=chat_id, timestamp=message_id, name=emoji)
    except Exception as exc:
        response = getattr(exc, "response", None)
        try:
            error = response.get("error") if response is not None else None
        except Exception:
            error = None
        if error == "already_reacted":
            return _ok(action="add_reaction")
        return _err("action_failed", "Slack reactions_add failed")
    return _ok(action="add_reaction")


async def _telegram_set_thread_title(adapter, chat_id, thread_id, title):
    await adapter.rename_dm_topic(chat_id, int(thread_id), title)
    return _ok(action="set_thread_title")


async def _discord_set_thread_title(adapter, chat_id, thread_id, title):
    if await adapter.rename_thread(thread_id, title):
        return _ok(action="set_thread_title")
    return _err("action_failed", "discord thread rename failed")


_VERBS = {
    "add_reaction": {"telegram": _telegram_add_reaction, "discord": _discord_add_reaction,
                     "slack": _slack_add_reaction},
    "set_thread_title": {"telegram": _telegram_set_thread_title, "discord": _discord_set_thread_title},
}


class PlatformActions:
    """Per-plugin facade over the live gateway adapter registry.

    Instances are cheap and hold only the owning plugin id; the gateway runner and adapters are
    resolved at call time so a facade created before the gateway starts (plugin ``register()`` runs
    first) still works once adapters connect.
    """

    def __init__(self, plugin_id: str):
        self._plugin_id = plugin_id

    # -- shared plumbing ----------------------------------------------------

    def _capability_granted(self) -> bool:
        try:
            from hermes_cli.plugin_capabilities import plugin_capability_granted

            return plugin_capability_granted(self._plugin_id, CAPABILITY_ID)
        except Exception:
            # Ground rule: failure to read consent state = not granted.
            logger.debug("platform_actions capability check failed for %s", self._plugin_id, exc_info=True)
            return False

    def _resolve_adapter(self, platform: str, chat_id: str = "", thread_id: str = ""):
        """Return ``(adapter, error_dict)``; exactly one is non-None."""
        try:
            from gateway.run import _gateway_runner_ref

            runner = _gateway_runner_ref()
        except Exception:
            runner = None
        if runner is None:
            return None, _err("gateway_unavailable", "no gateway runner is active in this process")
        try:
            from gateway.config import Platform

            platform_enum = Platform(str(platform).strip().lower())
        except Exception:
            return None, _err("unknown_platform", f"unknown platform {platform!r}")
        # Multiplex/Team-Gateway: a secondary profile's adapters live in runner._profile_adapters,
        # not runner.adapters. Every adapter-resolution path goes through the same profile-aware,
        # fail-closed lookup so a plugin scoped to one profile can never act through another
        # profile's bot identity. The bare default-profile lookup is only for a runner predating
        # _authorization_adapter (defensive, not expected).
        resolve_fn = getattr(runner, "_authorization_adapter", None)
        if callable(resolve_fn):
            try:
                from hermes_cli.profiles import get_active_profile_name

                profile_name = get_active_profile_name()
            except Exception:
                # Fail closed: an unresolvable profile must not degrade to the default profile's bot.
                logger.debug(
                    "platform_actions: profile resolution failed for %s",
                    self._plugin_id, exc_info=True,
                )
                return None, _err(
                    "adapter_not_registered",
                    f"no {platform_enum.value} adapter is registered "
                    "(active profile could not be resolved)",
                )
            adapter = resolve_fn(platform_enum, profile_name)
            # A shared-bot satellite's map is the primary's bots; the caller-chosen chat must be
            # routed to it (#147602).
            if adapter is not None and not runner._shared_bot_target_allowed(
                    platform_enum, profile_name, chat_id, thread_id):
                return None, _err("adapter_not_registered",
                                  f"{platform_enum.value}:{chat_id} is not routed to profile {profile_name}")
        else:
            adapter = getattr(runner, "adapters", {}).get(platform_enum)
        if adapter is None:
            return None, _err("adapter_not_registered", f"no {platform_enum.value} adapter is registered")
        try:
            connected = bool(adapter.is_connected)
        except Exception:
            connected = False
        if not connected:
            return None, _err("adapter_disconnected", f"the {platform_enum.value} adapter is not connected")
        return adapter, None

    def _gate(self, platform: str, **required: Any):
        """Run the shared gate chain. Returns ``(adapter, error_dict)``."""
        if not self._capability_granted():
            return None, _err(
                "capability_not_granted",
                f"plugin {self._plugin_id!r} lacks the {CAPABILITY_ID!r} "
                "capability (grant via consent flow or "
                f"plugins.entries.{self._plugin_id}.allow_platform_actions)",
            )
        for name, value in required.items():
            if not isinstance(value, str) or not value.strip():
                return None, _err("invalid_argument", f"{name} must be a non-empty string")
        return self._resolve_adapter(platform, required.get("chat_id", ""),
                                     required.get("thread_id") or _turn_message_thread(platform, required))

    async def _run(self, verb: str, platform: str, *args: str, **required: Any) -> dict[str, Any]:
        """Gate, dispatch *verb* to the adapter's platform implementation, audit, return."""
        adapter, error = self._gate(platform, **required)
        if error is None and adapter is not None:
            try:
                impl = _VERBS[verb].get(getattr(adapter.platform, "value", None))
                if impl is None:
                    result = _err("unsupported_platform_action", f"{verb} is not implemented for {platform}")
                else:
                    result = await impl(adapter, *args)
            except Exception as exc:
                result = _err("action_failed", str(exc)[:512])
        else:
            result = error or _err("gateway_unavailable")
        self._audit(verb, platform, result)
        return result

    # -- v1 verbs -----------------------------------------------------------

    async def add_reaction(self, platform: str, chat_id: str, message_id: str, emoji: str,
                           *, source: dict[str, Any] | None = None) -> dict[str, Any]:
        """Add/set an emoji reaction on a platform message."""
        platform_value = str(platform).strip().lower()
        if platform_value == "slack":
            return await self._run_slack_reaction(chat_id, message_id, emoji, source)
        return await self._run(
            "add_reaction", platform, chat_id, message_id, emoji,
            chat_id=chat_id, message_id=message_id, emoji=emoji,
        )

    async def _run_slack_reaction(self, chat_id: str, message_id: str, emoji: str,
                                  source: dict[str, Any] | None) -> dict[str, Any]:
        required = {"platform", "chat_id", "scope_id", "user_id", "thread_id"}
        if not self._capability_granted():
            result = _err("capability_not_granted", f"plugin {self._plugin_id!r} lacks {CAPABILITY_ID!r}")
        elif any(not isinstance(v, str) or not v.strip() for v in (chat_id, message_id, emoji)):
            result = _err("invalid_argument", "chat_id, message_id and emoji must be non-empty strings")
        elif not isinstance(source, dict) or not required.issubset(source):
            result = _err("invalid_argument", "Slack reaction requires a complete source snapshot")
        elif (source.get("platform") != "slack" or source.get("chat_id") != chat_id
              or not isinstance(source.get("scope_id"), str) or not source["scope_id"].strip()
              or not isinstance(source.get("user_id"), str) or not source["user_id"].strip()
              or (source.get("thread_id") is not None and
                  (not isinstance(source.get("thread_id"), str) or not source["thread_id"].strip()))
              or (source.get("parent_chat_id") is not None and
                  (not isinstance(source.get("parent_chat_id"), str)
                   or not source["parent_chat_id"].strip()
                   or source["parent_chat_id"] != chat_id))
              or (source.get("message_id") is not None and source.get("message_id") != message_id)
              or (source.get("guild_id") is not None and source.get("guild_id") != source.get("scope_id"))):
            result = _err("invalid_argument", "Slack source does not match reaction target")
        else:
            try:
                from hermes_cli.profiles import get_active_profile_name
                from gateway.config import Platform
                from gateway.run import _gateway_runner_ref
                from gateway.session import SessionSource
                profile = get_active_profile_name()
                if not isinstance(profile, str) or not profile.strip():
                    result = _err("adapter_not_registered", "active profile could not be resolved")
                    self._audit("add_reaction", "slack", result)
                    return result
                supplied = source.get("profile")
                if supplied is not None and supplied != profile:
                    result = _err("invalid_argument", "Slack source profile mismatch")
                else:
                    values = {key: source.get(key) for key in (
                        "chat_id", "scope_id", "user_id", "thread_id", "chat_type", "parent_chat_id",
                    )}
                    if values["chat_type"] is None:
                        values["chat_type"] = "channel"
                    values.update(platform=Platform.SLACK, profile=profile)
                    restored = SessionSource(**values)
                    runner = _gateway_runner_ref()
                    resolver = getattr(runner, "_delivery_adapter_for", None) if runner is not None else None
                    named_bots = _slack_route_bot_profiles(runner, restored)
                    if named_bots:
                        adapter = None
                        if len(named_bots) == 1:
                            bot = next(iter(named_bots))
                            adapter = runner._profile_adapters_map().get(bot, {}).get(Platform.SLACK)
                    else:
                        adapter = resolver(restored) if callable(resolver) else None
                    if adapter is None:
                        result = _err("adapter_not_registered", "no Slack delivery adapter for source")
                    elif getattr(getattr(adapter, "platform", None), "value", None) != "slack":
                        result = _err("adapter_not_registered", "resolved adapter is not Slack")
                    elif not _slack_adapter_authorized(
                            runner, adapter, restored, profile, Platform.SLACK, named_bots):
                        result = _err("adapter_not_registered", "Slack adapter does not own this source")
                    elif not bool(getattr(adapter, "is_connected", False)):
                        result = _err("adapter_disconnected", "Slack adapter is not connected")
                    else:
                        result = await _slack_add_reaction(adapter, chat_id, message_id, emoji, source)
            except Exception:
                logger.debug("platform_actions: Slack source reaction resolution failed", exc_info=True)
                result = _err("action_failed", "Slack reaction could not be resolved")
        self._audit("add_reaction", "slack", result)
        return result


    async def set_thread_title(self, platform: str, chat_id: str, thread_id: str, title: str) -> dict[str, Any]:
        """Rename a thread / forum topic."""
        return await self._run(
            "set_thread_title", platform, chat_id, thread_id, title,
            chat_id=chat_id, thread_id=thread_id, title=title,
        )

    def _audit(self, verb: str, platform: str, result: dict[str, Any]) -> None:
        """Every platform action is logged (the #64176 'all actions logged' rule)."""
        logger.info(
            "platform_action plugin=%s verb=%s platform=%s ok=%s%s",
            self._plugin_id,
            verb,
            platform,
            result.get("ok"),
            "" if result.get("ok") else f" error={result.get('error')}",
        )


def _slack_adapter_authorized(runner, adapter, source, profile, platform, named_bots) -> bool:
    """Prove adapter ownership or exact destination routing before use of a shared bot."""
    owns = getattr(runner, "_owning_profile", None)
    if not callable(owns):
        return False
    try:
        registered, owner = owns(adapter, platform)
        if not registered:
            return False
        if named_bots:
            return named_bots == {owner}
        if owner == profile:
            return True
        primary_profile = getattr(runner, "_primary_profile_name", None) or "default"
        if owner is not None:
            return False
        if profile == primary_profile:
            return True
        routed = getattr(runner, "_routed_primary_adapter", None)
        return callable(routed) and routed(source) is adapter
    except Exception:
        logger.debug("platform_actions: Slack adapter ownership check failed", exc_info=True)
        return False


def _slack_route_bot_profiles(runner, source) -> set[str]:
    """Find named bots whose winning inbound route binds this source to the caller."""
    routes = getattr(getattr(runner, "config", None), "profile_routes", ())
    if not routes:
        return set()

    from gateway.profile_routing import match_profile_route
    candidates = {route.bot_profile for route in routes if route.enabled and route.bot_profile}
    matched = set()
    for bot in candidates:
        route = match_profile_route(
            routes, "slack", guild_id=source.scope_id, chat_id=source.chat_id,
            thread_id=source.thread_id, user_id=source.user_id, adapter_profile=bot,
        )
        if route is not None and route.profile == source.profile:
            matched.add(bot)
    return matched
