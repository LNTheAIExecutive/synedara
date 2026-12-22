# gateway

The single entry point (guide §3.4).

- Caddy: `Caddyfile.local` (access=local) and `Caddyfile.online` (access=online) import
  the listener files `lan.caddy`, `public.caddy` and `auth-admin.caddy`. They read their
  values from the gateway container's environment as Caddy `{$VAR}` placeholders, so they
  are used from the checkout as they are and nothing is rendered.
- agentgateway: `agentgateway.yaml.tmpl` (OAuth-checked MCP edge), rendered by the
  installer into the runtime directory (mode 0600).
