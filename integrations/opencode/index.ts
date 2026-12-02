import { readFile } from "node:fs/promises"
import { join, normalize } from "node:path"
import { Plugin } from "@opencode/plugin"

const MAX_CHARS = 32000
const SPEECH_STYLE = [
  "SayLect automatic reading is on. Write user-facing replies so they make sense when read aloud.",
  "Lead with the answer and use short paragraphs. Prefer labeled lists over Markdown tables; repeat the relevant labels instead of relying on column positions.",
  "Introduce code, commands, or diagrams in plain language before showing them. Keep requested code, exact syntax, links, and other artifacts intact.",
  "If the user asks for a specific format, honor it and, when appropriate, add a brief spoken summary.",
].join(" ")

function spokenText(text: string) {
  return Array.from(text
    .replace(/^[ \t]*(?:`{3,}|~{3,}).*[\s\S]*?(?:^[ \t]*(?:`{3,}|~{3,})[ \t]*$|$(?![\s\S]))/gm, "")
    .replace(/\[([^\]\n]+)\]\([^)]+\)/g, "$1")
    .replace(/^[ \t]{0,3}(?:#{1,6}|[-*+]|>) +/gm, "")
    .replace(/[`*_]/g, "")
    .trim()).slice(0, MAX_CHARS).join("")
}

export default Plugin.define({
  id: "saylect",
  async setup(ctx) {
    if (process.platform !== "win32" || !process.env.LOCALAPPDATA) return
    const endpoint = join(process.env.LOCALAPPDATA, "SayLect", "opencode.json")
    const controller = new AbortController()
    const seen = new Set<string>()
    const localDirectory = normalize(ctx.location.directory).toLowerCase()

    async function activeEndpoint() {
      // No endpoint file means the tray toggle is off or SayLect is not running.
      try {
        const { port, authorization } = JSON.parse(await readFile(endpoint, "utf8"))
        if (Number.isInteger(port) && port > 0 && port <= 65535 &&
            typeof authorization === "string") return { port, authorization }
      } catch {
        // Missing or invalid endpoint: leave normal formatting and delivery alone.
      }
    }

    async function isTopLevelSession(sessionID: string) {
      const sessionResult = await ctx.session.get({ sessionID })
      const session = "data" in sessionResult ? sessionResult.data : sessionResult
      return !session.parentID && normalize(session.location.directory).toLowerCase() === localDirectory &&
        session.location.workspaceID === ctx.location.workspaceID
    }

    await ctx.session.hook("context", async event => {
      if (await activeEndpoint() && await isTopLevelSession(event.sessionID).catch(() => false)) {
        event.system.push({ type: "text", text: SPEECH_STYLE })
      }
    })

    async function readReply(sessionID: string, created: number) {
      const target = await activeEndpoint()
      if (!target || !await isTopLevelSession(sessionID)) return
      const { port, authorization } = target
      const context = await ctx.session.context({ sessionID })
      const messages = "data" in context ? context.data : context
      for (let i = messages.length - 1; i >= 0; i--) {
        const message = messages[i]
        if (message.type === "user" || message.type === "synthetic") return
        if (message.type !== "assistant") continue
        if (message.finish === "tool-calls" || message.error ||
            !message.time.completed || message.time.completed > created ||
            created - message.time.completed > 60_000 || seen.has(message.id)) return
        const text = spokenText(message.content.flatMap(part =>
          part.type === "text" ? [part.text] : []).join("\n\n"))
        if (!text) return
        seen.add(message.id)
        if (seen.size > 256) seen.delete(seen.values().next().value!)
        await fetch(`http://127.0.0.1:${port}/reply`, {
          method: "POST",
          headers: { authorization, "content-type": "text/plain; charset=utf-8" },
          body: text,
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(3000)]),
        })
        return
      }
    }

    void (async () => {
      for await (const event of ctx.event.subscribe({
        types: ["session.execution.succeeded"], signal: controller.signal,
      })) {
        // One server can load plugins for several directories.
        if (event.location && (normalize(event.location.directory).toLowerCase() !== localDirectory ||
            event.location.workspaceID !== ctx.location.workspaceID)) continue
        void readReply(event.data.sessionID, event.created).catch(error => {
          if (!controller.signal.aborted) console.warn("[saylect] reply delivery failed", error?.name)
        })
      }
    })().catch(error => {
      if (!controller.signal.aborted) console.warn("[saylect] subscription failed", error)
    })
    return () => controller.abort()
  },
})
