import { Container, getContainer } from "@cloudflare/containers";

interface Env {
  LYRA_BROWSER: DurableObjectNamespace<LyraBrowserContainer>;
  // Shared Bearer token, set with `wrangler secret put LYRA_MCP_TOKEN`.
  LYRA_MCP_TOKEN?: string;
}

const ENV_PREFIX = "LYRA_BROWSER_";

export class LyraBrowserContainer extends Container<Env> {
  defaultPort = 8765;
  // Longer than the owner-idle (900 s) and consent-wait (300 s) windows, so a
  // person pausing mid-task does not lose the browser's tabs and logins.
  sleepAfter = "30m";
  pingEndpoint = "localhost/healthz";

  constructor(ctx: DurableObjectState<{}>, env: Env) {
    super(ctx, env);
    // Every LYRA_BROWSER_* string var on the Worker reaches the server, so
    // settings change without rebuilding the image.
    const forwarded: Record<string, string> = {};
    for (const [name, value] of Object.entries(env as unknown as Record<string, unknown>)) {
      if (name.startsWith(ENV_PREFIX) && typeof value === "string") {
        forwarded[name] = value;
      }
    }
    // `lyra-browser --http` requires a bearer token of its own; the container gets the
    // Worker's, so the one credential guards both hops.
    if (env.LYRA_MCP_TOKEN) {
      forwarded.LYRA_BROWSER_HTTP_TOKEN = env.LYRA_MCP_TOKEN;
    }
    this.envVars = forwarded;
  }
}

const encoder = new TextEncoder();

// The container refuses a shorter LYRA_BROWSER_HTTP_TOKEN (lyra-browser --http).
const MIN_TOKEN_CHARS = 16;

// Fail closed: with no token configured, or one too short to be one, nobody is let in.
function authorized(request: Request, token: string | undefined): boolean {
  if (!token || token.length < MIN_TOKEN_CHARS) return false;
  const header = request.headers.get("Authorization") ?? "";
  if (!header.startsWith("Bearer ")) return false;
  const given = encoder.encode(header.slice("Bearer ".length));
  const wanted = encoder.encode(token);
  // timingSafeEqual needs equal lengths; the length itself is not a secret
  // worth hiding for a random token.
  if (given.byteLength !== wanted.byteLength) return false;
  return crypto.subtle.timingSafeEqual(given, wanted);
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const { pathname } = new URL(request.url);
    if (pathname !== "/mcp" && pathname !== "/mcp/") {
      return new Response("Not found", { status: 404 });
    }
    if (!authorized(request, env.LYRA_MCP_TOKEN)) {
      return new Response("Unauthorized", {
        status: 401,
        headers: { "WWW-Authenticate": 'Bearer realm="lyra-browser"' },
      });
    }
    // The server behind checks the same token (LYRA_BROWSER_HTTP_TOKEN), so the
    // Authorization header goes on with the request.
    const forward = new Request(request);
    // One name, one container: mcp-session-id state and the browser profile
    // live in a single instance.
    return getContainer(env.LYRA_BROWSER, "default").fetch(forward);
  },
} satisfies ExportedHandler<Env>;
