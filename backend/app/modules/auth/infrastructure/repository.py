from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import ConflictError
from app.modules.auth.domain.aggregate import (
    ApiKey,
    Invitation,
    InviteStatus,
    Role,
    SystemState,
    User,
)
from app.modules.auth.infrastructure.models import (
    ApiKeyModel,
    InvitationModel,
    RoleModel,
    SystemStateModel,
    UserModel,
)
from app.modules.shared.value_objects import ApiKeyId, EmailAddress, Permission, RoleId, UserId


class SQLUserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, user_id: UserId) -> User:
        model = await self._session.get(UserModel, str(user_id))
        if model is None:
            from app.core.exceptions import NotFoundError

            raise NotFoundError(f"User '{user_id}' not found")
        return await self._model_to_domain_user(model)

    async def get_by_username(self, username: str) -> User | None:
        cleaned = username.strip()
        if not cleaned:
            return None
        stmt = select(UserModel).where(func.lower(UserModel.username) == cleaned.lower())
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        if model is None:
            return None
        return await self._model_to_domain_user(model)

    async def get_by_email(self, email: str | None) -> User | None:
        if not email or not email.strip():
            return None
        stmt = select(UserModel).where(func.lower(UserModel.email) == email.strip().lower())
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        if model is None:
            return None
        return await self._model_to_domain_user(model)

    async def get_by_identifier(self, identifier: str) -> User | None:
        cleaned = identifier.strip()
        if not cleaned:
            return None
        user = await self.get_by_username(cleaned)
        if user is not None:
            return user
        return await self.get_by_email(cleaned)

    async def list(self) -> list[User]:
        stmt = select(UserModel).order_by(UserModel.display_name)
        result = await self._session.execute(stmt)
        users = []
        for model in result.scalars().all():
            users.append(await self._model_to_domain_user(model))
        return users

    async def save(self, user: User) -> None:
        stmt = (
            select(UserModel)
            .where(UserModel.id == str(user.user_id))
            .options(selectinload(UserModel.roles))
        )
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        user_role_ids = {str(r.role_id) for r in user.roles}
        email_val = str(user.email) if user.email is not None else None
        if model is None:
            model = UserModel(
                id=str(user.user_id),
                username=user.username,
                email=email_val,
                password_hash=user.password_hash,
                display_name=user.display_name,
                is_active=user.is_active,
                last_login_at=user.last_login_at,
                denied_permissions=list(user.denied_permissions),
                all_servers_access=bool(user.all_servers_access),
                roles=[],
            )
            self._session.add(model)
            existing_role_ids = set()
        else:
            model.username = user.username
            model.email = email_val
            model.password_hash = user.password_hash
            model.display_name = user.display_name
            model.is_active = user.is_active
            model.last_login_at = user.last_login_at
            model.denied_permissions = list(user.denied_permissions)
            model.all_servers_access = bool(user.all_servers_access)
            model.roles = [r for r in model.roles if r.id in user_role_ids]
            existing_role_ids = {r.id for r in model.roles}

        for role in user.roles:
            if str(role.role_id) not in existing_role_ids:
                role_model = await self._session.get(RoleModel, str(role.role_id))
                if role_model:
                    model.roles.append(role_model)
                    existing_role_ids.add(role_model.id)

        await self._session.flush()

        for api_key in user.api_keys:
            await self.save_api_key(api_key, str(user.user_id))

    async def delete(self, user_id: UserId) -> None:
        model = await self._session.get(UserModel, str(user_id))
        if model:
            await self._session.delete(model)
            await self._session.flush()

    async def save_role(self, role: Role) -> None:
        model = await self._session.get(RoleModel, str(role.role_id))
        if model is None:
            model = RoleModel(id=str(role.role_id))
            self._session.add(model)

        model.name = role.name
        model.description = role.description
        model.permissions = ",".join(str(p) for p in role.permissions)
        await self._session.flush()

    async def get_role(self, role_id: RoleId) -> Role | None:
        model = await self._session.get(RoleModel, str(role_id))
        if model is None:
            return None
        return self._model_to_domain_role(model)

    async def get_role_by_name(self, name: str) -> Role | None:
        stmt = select(RoleModel).where(RoleModel.name == name)
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        if model is None:
            return None
        return self._model_to_domain_role(model)

    async def count_users(self) -> int:
        from sqlalchemy import func

        stmt = select(func.count(UserModel.id))
        result = await self._session.execute(stmt)
        return result.scalar() or 0

    async def save_api_key(self, api_key: ApiKey, user_id: str = "") -> None:
        model = await self._session.get(ApiKeyModel, str(api_key.api_key_id))
        if model is None:
            model = ApiKeyModel(id=str(api_key.api_key_id))
            self._session.add(model)

        if user_id:
            model.user_id = user_id
        model.name = api_key.name
        model.prefix = api_key.prefix
        if api_key.key_hash:
            model.key_hash = api_key.key_hash
        model.permissions = ",".join(str(p) for p in api_key.permissions)
        model.expires_at = api_key.expires_at
        model.is_revoked = api_key.is_revoked
        await self._session.flush()

    async def _model_to_domain_user(self, model: UserModel) -> User:
        roles = [self._model_to_domain_role(r) for r in model.roles]

        api_keys_stmt = select(ApiKeyModel).where(ApiKeyModel.user_id == model.id)
        api_keys_result = await self._session.execute(api_keys_stmt)
        api_keys = [self._model_to_domain_api_key(m) for m in api_keys_result.scalars().all()]

        return User(
            user_id=UserId(model.id),
            username=model.username,
            email=EmailAddress(model.email) if model.email else None,
            password_hash=model.password_hash,
            display_name=model.display_name,
            roles=roles,
            api_keys=api_keys,
            is_active=model.is_active,
            created_at=model.created_at,
            last_login_at=model.last_login_at,
            denied_permissions=list(getattr(model, "denied_permissions", None) or []),
            all_servers_access=bool(getattr(model, "all_servers_access", False)),
        )

    def _model_to_domain_role(self, model: RoleModel) -> Role:
        perms = []
        for p_str in model.permissions.split(","):
            p_str = p_str.strip()
            if p_str:
                perms.append(Permission.parse(p_str))

        return Role(
            role_id=RoleId(model.id),
            name=model.name,
            permissions=perms,
            description=model.description,
        )

    def _model_to_domain_api_key(self, model: ApiKeyModel) -> ApiKey:
        perms = []
        for p_str in model.permissions.split(","):
            p_str = p_str.strip()
            if p_str:
                perms.append(Permission.parse(p_str))

        return ApiKey(
            api_key_id=ApiKeyId(model.id),
            name=model.name,
            prefix=model.prefix,
            key_hash=model.key_hash or "",
            permissions=perms,
            expires_at=model.expires_at,
            is_revoked=model.is_revoked,
            created_at=model.created_at,
        )


class SQLSystemStateRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, id: str = "default") -> SystemState:
        model = await self._session.get(SystemStateModel, id)
        if model is None:
            from app.core.local_auth import default_bootstrap_access_mode

            return SystemState(
                id=id,
                initialized=False,
                access_mode=default_bootstrap_access_mode(),
                password_configured=False,
            )
        return self._model_to_domain(model)

    async def get_with_lock(self, id: str = "default") -> SystemState:
        stmt = select(SystemStateModel).where(SystemStateModel.id == id).with_for_update()
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        if model is None:
            from app.core.local_auth import default_bootstrap_access_mode

            return SystemState(
                id=id,
                initialized=False,
                access_mode=default_bootstrap_access_mode(),
                password_configured=False,
            )
        return self._model_to_domain(model)

    async def save(self, system_state: SystemState, *, advance_authority: bool = False) -> None:
        model = await self._session.get(SystemStateModel, system_state.id)
        values = {
            "initialized": system_state.initialized,
            "access_mode": system_state.access_mode.value,
            "password_configured": system_state.password_configured,
            "require_local_capability": system_state.require_local_capability,
        }
        if model is None:
            self._session.add(SystemStateModel(id=system_state.id, **values))
            await self._session.flush()
            return
        if not advance_authority and all(getattr(model, k) == v for k, v in values.items()):
            return
        result = await self._session.execute(
            update(SystemStateModel)
            .where(
                SystemStateModel.id == system_state.id,
                SystemStateModel.local_authority_epoch == system_state.local_authority_epoch,
            )
            .values(**values, local_authority_epoch=SystemStateModel.local_authority_epoch + 1)
            .returning(SystemStateModel.id)
        )
        if result.scalar_one_or_none() is None:
            raise ConflictError("Local authority changed; reload and retry")

    def _model_to_domain(self, model: SystemStateModel) -> SystemState:
        return SystemState(
            id=model.id,
            initialized=model.initialized,
            access_mode=model.access_mode,
            password_configured=bool(model.password_configured),
            created_at=model.created_at,
            updated_at=model.updated_at,
            require_local_capability=bool(model.require_local_capability),
            local_authority_epoch=int(model.local_authority_epoch),
        )


class SQLInvitationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, invitation_id: str) -> Invitation | None:
        model = await self._session.get(InvitationModel, invitation_id)
        if model is None:
            return None
        return self._model_to_domain(model)

    async def get_by_token_hash(self, token_hash: str) -> Invitation | None:
        stmt = select(InvitationModel).where(InvitationModel.token_hash == token_hash)
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        if model is None:
            return None
        return self._model_to_domain(model)

    async def list(self) -> list[Invitation]:
        stmt = select(InvitationModel).order_by(InvitationModel.created_at.desc())
        result = await self._session.execute(stmt)
        return [self._model_to_domain(m) for m in result.scalars().all()]

    async def save(self, invitation: Invitation) -> None:
        model = await self._session.get(InvitationModel, invitation.invitation_id)
        if model is None:
            model = InvitationModel(id=invitation.invitation_id)
            self._session.add(model)

        model.token_hash = invitation.token_hash
        model.token_prefix = invitation.token_prefix
        model.creator_id = invitation.creator_id
        model.email = invitation.email
        model.global_role = invitation.global_role
        model.server_id = invitation.server_id
        model.server_role = invitation.server_role
        model.server_ids_json = list(invitation.server_ids)
        model.denied_permissions_json = list(invitation.denied_permissions)
        model.all_servers_access = bool(invitation.all_servers_access)
        model.status = str(
            invitation.status.value
            if isinstance(invitation.status, InviteStatus)
            else invitation.status
        )
        model.max_uses = invitation.max_uses
        model.use_count = invitation.use_count
        model.expires_at = invitation.expires_at
        model.used_at = invitation.used_at
        await self._session.flush()

    async def atomic_consume(
        self,
        invitation_id: str,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Atomically verify and consume one invitation use in a single conditional UPDATE."""
        now_utc = (
            datetime.now(UTC)
            if now is None
            else (now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC))
        )
        stmt = (
            update(InvitationModel)
            .where(
                InvitationModel.id == invitation_id,
                InvitationModel.status == InviteStatus.ACTIVE.value,
                or_(
                    InvitationModel.expires_at.is_(None),
                    InvitationModel.expires_at > now_utc,
                ),
                InvitationModel.use_count < InvitationModel.max_uses,
            )
            .values(
                use_count=InvitationModel.use_count + 1,
                used_at=now_utc,
                updated_at=now_utc,
                status=case(
                    (
                        InvitationModel.use_count + 1 >= InvitationModel.max_uses,
                        InviteStatus.USED.value,
                    ),
                    else_=InvitationModel.status,
                ),
            )
            .execution_options(synchronize_session=False)
        )
        result = await self._session.execute(stmt)
        return (result.rowcount or 0) == 1

    async def atomic_consume_by_token_hash(
        self,
        token_hash: str,
        *,
        now: datetime | None = None,
    ) -> Invitation | None:
        """First-write atomic consume by token digest to avoid SQLite stale read snapshots."""
        now_utc = (
            datetime.now(UTC)
            if now is None
            else (now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC))
        )
        stmt = (
            update(InvitationModel)
            .where(
                InvitationModel.token_hash == token_hash,
                InvitationModel.status == InviteStatus.ACTIVE.value,
                or_(
                    InvitationModel.expires_at.is_(None),
                    InvitationModel.expires_at > now_utc,
                ),
                InvitationModel.use_count < InvitationModel.max_uses,
            )
            .values(
                use_count=InvitationModel.use_count + 1,
                used_at=now_utc,
                updated_at=now_utc,
                status=case(
                    (
                        InvitationModel.use_count + 1 >= InvitationModel.max_uses,
                        InviteStatus.USED.value,
                    ),
                    else_=InvitationModel.status,
                ),
            )
            .execution_options(synchronize_session=False)
        )
        result = await self._session.execute(stmt)
        if (result.rowcount or 0) != 1:
            return None
        return await self.get_by_token_hash(token_hash)

    def _model_to_domain(self, model: InvitationModel) -> Invitation:
        raw_server_ids = getattr(model, "server_ids_json", None)
        resolved_server_ids = list(raw_server_ids) if isinstance(raw_server_ids, list) else []
        if not resolved_server_ids and model.server_id:
            resolved_server_ids = [model.server_id]
        raw_denied = getattr(model, "denied_permissions_json", None)
        resolved_denied = list(raw_denied) if isinstance(raw_denied, list) else []
        return Invitation(
            invitation_id=model.id,
            token_hash=model.token_hash,
            token_prefix=model.token_prefix,
            creator_id=model.creator_id,
            email=model.email,
            global_role=model.global_role,
            server_id=model.server_id,
            server_role=model.server_role,
            server_ids=resolved_server_ids,
            denied_permissions=resolved_denied,
            all_servers_access=bool(getattr(model, "all_servers_access", False)),
            status=model.status,
            max_uses=model.max_uses,
            use_count=model.use_count,
            expires_at=model.expires_at,
            used_at=model.used_at,
            created_at=model.created_at,
            updated_at=model.updated_at,
        )
