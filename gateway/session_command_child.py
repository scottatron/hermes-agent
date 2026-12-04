"""An owner-bound, create-only capability for canonical local plugin slash commands."""

import asyncio
from contextlib import contextmanager
from functools import partial
import hashlib
import json
import sqlite3
import uuid

from gateway.config import Platform
from gateway.owner_identity import same_owner
from gateway.session_persistence import authority_persistence
from persistence.core.errors import STORE_FAILURES, AuthorityRefusal


@contextmanager
def command_child(connection, ref, command, invocation_id):
    """Bind the creator to this command, caller and route, not to plugin-supplied parameters.

    Both slash verbs share the registered name and the caller's optional invocation identity.
    No stable identity is manufactured across separate RPCs when the client sends none.
    """
    authority, actor = connection.authority, connection.actor
    loop = asyncio.get_running_loop()
    active = True
    seed = json.dumps([ref.session_id, command, invocation_id or uuid.uuid4().hex])
    request_id = 'plugin-slash-child:' + hashlib.sha256(seed.encode()).hexdigest()

    async def create_empty_child():
        from gateway.session_local import commit_local_session, stage_local_session
        from gateway.session_policy import policy_for_source
        from gateway.session_runtime_workers import tracked_write

        if not active or asyncio.get_running_loop() is not loop:
            raise AuthorityRefusal('permission_denied')
        authority.authorize(actor, ref, 'session:control')
        source = authority.sessions[ref.session_id].source
        if (getattr(source, 'platform', None) != Platform.LOCAL
                or not same_owner(source.user_id, actor.subject)):
            raise AuthorityRefusal('permission_denied')
        policy = policy_for_source(authority.runner, source)
        if policy is None or policy.source not in {'cli', 'tui', 'gui'}:
            raise AuthorityRefusal('unsupported_command')
        # Only the parent's workspace and restrictive launch flags carry over. No editor,
        # client environment, model-selection flags, approvals or launch credentials do.
        params = {'request_id': request_id, 'source': policy.source, 'cwd': policy.cwd}
        if json.loads(policy.request_json).get('cwd_explicit') is True:
            params['cwd_explicit'] = True
        if policy.safe_mode:
            params['safe_mode'] = True
        if policy.ignore_user_config:
            params['ignore_user_config'] = True
        try:
            staged = stage_local_session(authority, actor, params, parent_session_id=authority.physical_target(ref))
            if isinstance(staged, dict):
                await tracked_write(authority, partial(commit_local_session, authority_persistence(authority),
                                                       epoch=authority.epoch, receipt=staged))
                return staged['session_id']
            return staged.session_id
        except (sqlite3.Error, *STORE_FAILURES) as exc:
            raise AuthorityRefusal('storage_unavailable') from exc

    try:
        yield create_empty_child
    finally:
        active = False
