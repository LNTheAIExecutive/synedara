"""Keycloak realm for MCP OAuth (guide §4, access=online), through kcadm.sh in the auth container.

Fresh install: realm, audience client scope as a realm default, the MCP OAuth user, and the
anonymous dynamic-client-registration policy web assistants need (Phase 2 report §6).
Restored Keycloak data: an existing realm is reused and never recreated (guide §6.4);
only missing pieces are added.
"""
import json
import shlex

from .stack import AUTH
from .util import SynedaraError, info, record_change

KCADM = "/opt/keycloak/bin/kcadm.sh"
SCOPE = "synedara-mcp-audience"
MCP_USER = "synedara-mcp"
# Keycloak's declarative user profile requires these of a user, and VERIFY_PROFILE asks for missing ones at sign-in
# (read from the pinned 26.7.2 realm: `kcadm get users/profile`, email/firstName/lastName "required" for "user").


def profile(settings):
    return {"email": f"{MCP_USER}@{settings['SYNEDARA_AUTH_HOSTNAME']}", "firstName": "Synedara", "lastName": "MCP"}


class Kcadm:
    def __init__(self, stack, secrets):
        self.stack = stack
        self.secrets = secrets
        self.logged_in = False

    def run(self, script, check=True):
        """Run `script` in the auth container; admin credentials travel as env, never in host argv."""
        env = {"KC_ADMIN_USER": self.secrets["SYNEDARA_KC_ADMIN_USER"],
               "KC_ADMIN_PASSWORD": self.secrets["SYNEDARA_KC_ADMIN_PASSWORD"],
               "KC_USER_PASSWORD": self.secrets["SYNEDARA_MCP_OAUTH_USER_PASSWORD"]}
        login = (f'{KCADM} config credentials --server http://localhost:8080 --realm master '
                 f'--user "$KC_ADMIN_USER" --password "$KC_ADMIN_PASSWORD" >/dev/null && ')
        return self.stack.exec(AUTH, ["sh", "-c", login + script], secret_env=env, check=check, timeout=120)

    def json(self, script):
        out = self.run(script).stdout
        try:
            return json.loads(out) if out.strip() else None
        except json.JSONDecodeError:
            raise SynedaraError(f"unexpected kcadm output: {out[:300]}")


def ensure_realm(stack, settings, secrets, password_changed=False):
    """Returns True when the realm was created now (the MCP edge loads its keys at start: restart it)."""
    realm = settings["SYNEDARA_REALM"]
    audience = settings["SYNEDARA_MCP_URL"].rstrip("/") + "/mcp"
    trusted = [h.strip() for h in settings.get("SYNEDARA_DCR_TRUSTED_HOSTS", "").split(",") if h.strip()]
    kc = Kcadm(stack, secrets)
    r = shlex.quote(realm)
    exists = kc.run(f"{KCADM} get realms/{r} --fields realm", check=False).returncode == 0
    if exists:
        info(f"  realm {realm}: exists, reused")
    else:
        kc.run(f"{KCADM} create realms -s realm={r} -s enabled=true")
        info(f"  realm {realm}: created")

    scopes = kc.json(f"{KCADM} get client-scopes -r {r} --fields id,name") or []
    scope = next((s for s in scopes if s.get("name") == SCOPE), None)
    if not scope:
        kc.run(f"{KCADM} create client-scopes -r {r} -s name={SCOPE} -s protocol=openid-connect")
        scopes = kc.json(f"{KCADM} get client-scopes -r {r} --fields id,name") or []
        scope = next(s for s in scopes if s.get("name") == SCOPE)
        mapper = {"name": "mcp-audience", "protocol": "openid-connect", "protocolMapper": "oidc-audience-mapper",
                  "config": {"included.custom.audience": audience, "access.token.claim": "true",
                             "id.token.claim": "false"}}
        kc.run(f"{KCADM} create client-scopes/{scope['id']}/protocol-mappers/models -r {r} "
               f"-b {shlex.quote(json.dumps(mapper))}")
        info(f"  client scope {SCOPE}: created (audience {audience})")
    defaults = kc.json(f"{KCADM} get realms/{r}/default-default-client-scopes") or []
    if not any(d.get("id") == scope["id"] for d in defaults):
        kc.run(f"{KCADM} update realms/{r}/default-default-client-scopes/{scope['id']}")

    wanted = profile(settings)
    users = kc.json(f"{KCADM} get users -r {r} -q username={MCP_USER} "
                    "--fields id,username,email,firstName,lastName,emailVerified") or []
    if not users:
        fields = " ".join(f"-s {k}={shlex.quote(v)}" for k, v in wanted.items())
        kc.run(f"{KCADM} create users -r {r} -s username={MCP_USER} -s enabled=true {fields} -s emailVerified=true")
        kc.run(f'{KCADM} set-password -r {r} --username {MCP_USER} --new-password "$KC_USER_PASSWORD"')
        info(f"  user {MCP_USER}: created")
    else:  # reused (guide §4); only what the user profile requires and the user lacks is filled in
        user = users[0]
        missing = {k: v for k, v in wanted.items() if not user.get(k)}
        if missing or not user.get("emailVerified"):
            fields = " ".join(f"-s {k}={shlex.quote(v)}" for k, v in missing.items())
            kc.run(f"{KCADM} update users/{shlex.quote(user['id'])} -r {r} {fields} -s emailVerified=true")
            info(f"  user {MCP_USER}: profile completed ({', '.join([*missing, 'emailVerified'])})")
            record_change(f"realm {realm}: user {MCP_USER} profile completed")
    if users and password_changed:
        kc.run(f'{KCADM} set-password -r {r} --username {MCP_USER} --new-password "$KC_USER_PASSWORD"')
        info(f"  user {MCP_USER}: password updated")
        record_change(f"realm {realm}: user {MCP_USER} password updated")

    policy_type = "org.keycloak.services.clientregistration.policy.ClientRegistrationPolicy"
    components = kc.json(f"{KCADM} get components -r {r} -q type={policy_type}") or []
    # Web assistants register asking for every scope the realm advertises (openid and all client scopes, in
    # the order of scopes_supported); Keycloak's default Allowed Client Scopes policy trusts only the realm's
    # default scopes, so `openid` and `service_account` refuse the registration. Allow exactly what it advertises.
    policy = next((c for c in components if c.get("providerId") == "allowed-client-templates"
                   and c.get("subType") == "anonymous"), None)
    if policy:
        config = policy.get("config") or {}
        have = config.get("allowed-client-scopes", [])
        advertised = ["openid", *sorted(s["name"] for s in scopes if s.get("name"))]
        missing = [name for name in advertised if name not in have]
        if missing:
            policy["config"] = {**config, "allowed-client-scopes": [*have, *missing]}
            kc.run(f"{KCADM} update components/{policy['id']} -r {r} -b {shlex.quote(json.dumps(policy))}")
            info(f"  dynamic client registration: scopes allowed: {', '.join(missing)}")
            record_change(f"realm {realm}: dynamic client registration allows scopes {', '.join(missing)}")
    hosts = next((c for c in components if c.get("providerId") == "trusted-hosts"
                  and c.get("subType") == "anonymous"), None)
    if trusted:
        if not hosts:
            raise SynedaraError(f"realm {realm}: no anonymous trusted-hosts registration policy found")
        hosts["config"] = {**hosts.get("config", {}),
                           "host-sending-registration-request-must-match": ["false"],
                           "client-uris-must-match": ["true"], "trusted-hosts": trusted}
        kc.run(f"{KCADM} update components/{hosts['id']} -r {r} -b {shlex.quote(json.dumps(hosts))}")
        info(f"  dynamic client registration: trusted hosts {', '.join(trusted)}")
        return not exists
    if hosts and (hosts.get("config") or {}).get("trusted-hosts"):
        # An emptied setting clears what an earlier configure trusted (guide 7.1).
        hosts["config"] = {**hosts["config"], "trusted-hosts": []}
        kc.run(f"{KCADM} update components/{hosts['id']} -r {r} -b {shlex.quote(json.dumps(hosts))}")
        info("  dynamic client registration: trusted hosts cleared")
        record_change(f"realm {realm}: trusted hosts cleared")
    info("  dynamic client registration: no trusted hosts set (SYNEDARA_DCR_TRUSTED_HOSTS); "
         "web assistants cannot register themselves until it is set")
    return not exists
