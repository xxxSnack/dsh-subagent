// Thin multi-session headless companion plugin for DeepSeek Harness (dsh).
// Zero external imports: uses Node.js built-ins and Cordis runtime `ctx` only.
import { randomUUID } from "node:crypto";
import { resolve } from "node:path";
import { createInterface } from "node:readline";

export const name = "dsh-companion";
export const inject = ["agents"];

function deepFreeze(value) {
  if (value !== null && typeof value === "object" && !Object.isFrozen(value)) {
    Object.freeze(value);
    for (const key of Object.keys(value)) {
      deepFreeze(value[key]);
    }
  }
  return value;
}

function makeUserMessage(contentBlocks) {
  return deepFreeze(
    structuredClone({
      id: randomUUID(),
      role: "user",
      content: contentBlocks,
      source: { kind: "user" },
    }),
  );
}

function makeCancelCause(reason = "cancelled by user") {
  const err = new Error(reason);
  err.kind = "user";
  return err;
}

function makeUserQuestionError(message, code, cause) {
  const err = new Error(message, cause === undefined ? undefined : { cause });
  err.name = "UserQuestionError";
  err.code = code;
  return err;
}

function anySignal(signals) {
  // why: AbortSignal.any 需要 Node.js >= 20.3；低版本（如 Node 18 LTS）回退到手动事件监听并在完成后释放。
  if (typeof AbortSignal.any === "function") {
    return { signal: AbortSignal.any(signals), dispose() {} };
  }
  const controller = new AbortController();
  const listeners = [];
  const onAbort = (event) => {
    dispose();
    controller.abort(event?.target?.reason);
  };
  const dispose = () => {
    for (const [sig, fn] of listeners) {
      sig.removeEventListener("abort", fn);
    }
    listeners.length = 0;
  };
  for (const sig of signals) {
    if (sig.aborted) {
      dispose();
      controller.abort(sig.reason);
      return { signal: controller.signal, dispose() {} };
    }
    sig.addEventListener("abort", onAbort, { once: true });
    listeners.push([sig, onAbort]);
  }
  return { signal: controller.signal, dispose };
}

function parseHostAnswer(value, questionIds) {
  const badAnswer = () => {
    throw makeUserQuestionError(
      "SDK host must answer each question id exactly once with selected labels and optional custom text",
      "BAD_ANSWER",
    );
  };
  if (value !== null && typeof value === "object" && "cancelled" in value) {
    if (value.cancelled !== true || Object.keys(value).length !== 1) return badAnswer();
    throw makeUserQuestionError("The user dismissed the SDK question", "ASK_CANCELLED");
  }
  if (value === null || typeof value !== "object" || !Array.isArray(value.answers)) {
    return badAnswer();
  }
  const answers = value.answers.map((answer) => {
    if (
      answer === null ||
      typeof answer !== "object" ||
      typeof answer.id !== "string" ||
      !Array.isArray(answer.selected) ||
      !answer.selected.every((label) => typeof label === "string") ||
      // why: OpenAI strict-mode 等宿主可能将可选 custom 字段显式传为 null，此处视为未提供。
      ("custom" in answer && answer.custom !== null && typeof answer.custom !== "string")
    ) {
      return badAnswer();
    }
    return {
      id: answer.id,
      selected: answer.selected,
      ...(answer.custom !== undefined && answer.custom !== null ? { custom: answer.custom } : {}),
    };
  });
  const ids = new Set(answers.map((a) => a.id));
  if (
    ids.size !== answers.length ||
    answers.length !== questionIds.length ||
    !questionIds.every((id) => ids.has(id))
  ) {
    return badAnswer();
  }
  return { answers };
}

function formatError(error) {
  if (error instanceof Error) return error.message || error.name;
  return String(error);
}

class StdioJsonRpcTransport {
  constructor(input, output) {
    this.input = input;
    this.output = output;
    this.rl = null;
    this.requestHandler = null;
    this.nextId = 0;
    this.pending = new Map();
    this.closed = false;
    this.writeQueue = Promise.resolve();
  }

  onRequest(handler) {
    this.requestHandler = handler;
  }

  start() {
    if (this.rl !== null) return;
    this.rl = createInterface({ input: this.input, crlfDelay: Infinity });
    this.rl.on("line", (line) => {
      const trimmed = line.trim();
      if (!trimmed) return;
      let frame;
      try {
        frame = JSON.parse(trimmed);
      } catch {
        return;
      }
      if (frame === null || typeof frame !== "object") return;
      void this.#handleFrame(frame);
    });
    this.rl.on("close", () => {
      this.#failAllPending(new Error("stdin closed"));
    });
  }

  async #handleFrame(frame) {
    const hasId = frame.id !== undefined && frame.id !== null;
    const method = typeof frame.method === "string" ? frame.method : undefined;

    if (hasId && method === undefined) {
      const entry = this.pending.get(String(frame.id));
      if (!entry) return;
      this.pending.delete(String(frame.id));
      entry.cleanup();
      if (frame.error && typeof frame.error === "object") {
        entry.reject(new Error(String(frame.error.message || "JSON-RPC error")));
      } else {
        entry.resolve(frame.result);
      }
      return;
    }

    if (!hasId || method === undefined) return;
    const params = frame.params && typeof frame.params === "object" ? frame.params : {};
    if (!this.requestHandler) {
      this.send({
        jsonrpc: "2.0",
        id: frame.id,
        error: { code: -32601, message: `method not found: ${method}` },
      });
      return;
    }
    try {
      const result = await this.requestHandler(method, params);
      this.send({ jsonrpc: "2.0", id: frame.id, result: result ?? {} });
    } catch (error) {
      this.send({
        jsonrpc: "2.0",
        id: frame.id,
        error: { code: -32000, message: formatError(error) },
      });
    }
  }

  send(frame) {
    if (this.closed) return;
    const line = JSON.stringify(frame) + "\n";
    this.writeQueue = this.writeQueue.then(
      () =>
        new Promise((res) => {
          if (this.closed || this.output.destroyed) {
            res();
            return;
          }
          try {
            const ok = this.output.write(line, "utf8", () => res());
            if (!ok) {
              this.output.once("drain", () => res());
            }
          } catch {
            res();
          }
        }),
    );
  }

  notify(method, params) {
    this.send({ jsonrpc: "2.0", method, params });
  }

  request(method, params, signal) {
    if (this.closed) return Promise.reject(new Error("transport closed"));
    if (signal?.aborted) return Promise.reject(signal.reason ?? new Error("aborted"));

    this.nextId += 1;
    const id = `srv_cmp_${this.nextId}`;
    return new Promise((res, rej) => {
      const onAbort = () => {
        const entry = this.pending.get(id);
        if (!entry) return;
        this.pending.delete(id);
        entry.cleanup();
        rej(signal.reason ?? new Error("aborted"));
      };
      const cleanup = () => {
        if (signal) signal.removeEventListener("abort", onAbort);
      };
      this.pending.set(id, { resolve: res, reject: rej, cleanup });
      if (signal) signal.addEventListener("abort", onAbort, { once: true });
      this.send({ jsonrpc: "2.0", id, method, params });
    });
  }

  async flush() {
    await this.writeQueue;
  }

  #failAllPending(err) {
    for (const [id, entry] of this.pending.entries()) {
      this.pending.delete(id);
      entry.cleanup();
      entry.reject(err);
    }
  }

  close() {
    if (this.closed) return;
    this.closed = true;
    this.#failAllPending(new Error("transport closed"));
    try {
      this.rl?.close();
    } catch {
      // ignore
    }
    this.rl = null;
  }
}

class DshCompanionServer {
  constructor(ctx, transport) {
    this.ctx = ctx;
    this.transport = transport;
    this.defaultCwd = process.cwd();
    this.defaultProvider = undefined;
    this.defaultModel = undefined;
    this.defaultReasoningEffort = undefined;
    this.defaultMaxTokens = undefined;
    this.approvalRequests = false;
    this.userQuestionsEnabled = false;
    this.initialized = false;
    this.shuttingDown = false;
    this.shutdownTask = null;
    this.lifetime = new AbortController();
    this.sessions = new Map();
    this.sessionCreations = new Map();
    this.disposers = [];

    this.#subscribeEvents();
  }

  #subscribeEvents() {
    this.disposers.push(
      this.ctx.on("session/event", (session, event) => {
        // Never mutate session state synchronously inside session/event listeners.
        const rec = this.sessions.get(String(session.id));
        if (
          event?.type === "turn/end" &&
          rec?.handle?.agent?.session === session &&
          rec.failure !== undefined &&
          event.seq >= rec.failure.atOffset
        ) {
          rec.failure = undefined;
        }
        this.transport.notify("session.event", {
          sessionId: String(session.id),
          event,
        });
      }),
    );

    this.disposers.push(
      this.ctx.on("agent/error", ({ agent, error }) => {
        const rec = this.sessions.get(String(agent.session.id));
        if (rec?.handle?.agent !== agent) return;
        rec.failure = {
          error,
          atOffset: agent.session.seq,
        };
      }),
    );

    this.disposers.push(
      this.ctx.on("agent/status", ({ agent, status }) => {
        this.transport.notify("session.status", {
          sessionId: String(agent.session.id),
          status,
        });
      }),
    );

    this.disposers.push(
      this.ctx.on("approval/request", async (request, next) => {
        if (!this.approvalRequests || !this.#ownsAgent(request.agent)) return next();
        const sessionId = this.#rootSessionId(request.agent);
        const params = {
          sessionId,
          toolName: request.toolName,
          ...(request.callId === undefined ? {} : { callId: request.callId }),
          ...(request.reason === undefined ? {} : { reason: request.reason }),
        };
        const combined =
          request.signal === undefined
            ? { signal: this.lifetime.signal, dispose() {} }
            : anySignal([request.signal, this.lifetime.signal]);
        let result;
        try {
          result = await this.transport.request("approval/request", params, combined.signal);
        } finally {
          combined.dispose();
        }
        if (
          result === null ||
          typeof result !== "object" ||
          (result.outcome !== "allowed-once" &&
            result.outcome !== "rejected" &&
            result.outcome !== "cancelled")
        ) {
          throw new TypeError(
            "approval/request response requires an allowed-once, rejected, or cancelled outcome",
          );
        }
        return result.outcome;
      }),
    );

    this.disposers.push(
      this.ctx.on("user-questions/request", async (request, next) => {
        const agent = request.agent;
        if (!this.userQuestionsEnabled || agent === undefined || !this.#ownsAgent(agent)) {
          return next();
        }
        const sessionId = this.#rootSessionId(agent);
        const params = {
          requestId: randomUUID(),
          sessionId,
          questions: request.questions,
        };
        const combined =
          request.signal === undefined
            ? { signal: this.lifetime.signal, dispose() {} }
            : anySignal([request.signal, this.lifetime.signal]);
        const signal = combined.signal;
        signal.throwIfAborted();
        const onCancel = () => {
          this.transport.notify("user-question.cancelled", {
            requestId: params.requestId,
            sessionId,
          });
        };
        signal.addEventListener("abort", onCancel, { once: true });
        try {
          const answer = await this.transport.request("user-question/ask", params, signal);
          return parseHostAnswer(
            answer,
            request.questions.map((q) => q.id),
          );
        } catch (error) {
          if (error && error.name === "UserQuestionError") throw error;
          throw makeUserQuestionError(
            signal.aborted
              ? "SDK user question was cancelled"
              : "SDK host could not answer the user question",
            signal.aborted ? "ASK_ABORTED" : "PROVIDER_ERROR",
            error,
          );
        } finally {
          signal.removeEventListener("abort", onCancel);
          combined.dispose();
        }
      }),
    );
  }

  #ownsAgent(agent) {
    if (!agent) return false;
    if (this.ctx.agents?.get(agent.id) !== agent) return false;
    const direct = this.sessions.get(String(agent.session.id));
    if (direct?.handle?.agent === agent) return true;
    const subagents = this.ctx.get("subagents");
    if (!subagents) return false;
    try {
      const root = subagents.rootOf(agent);
      return this.sessions.get(String(root.session.id))?.handle?.agent === root;
    } catch {
      return false;
    }
  }

  #rootSessionId(agent) {
    const directId = String(agent.session.id);
    if (this.sessions.get(directId)?.handle?.agent === agent) return directId;
    const subagents = this.ctx.get("subagents");
    if (subagents) {
      try {
        const root = subagents.rootOf(agent);
        if (root?.session?.id !== undefined) return String(root.session.id);
      } catch {
        // fall through
      }
    }
    return directId;
  }

  #assertLiveAgent(rec, sessionId) {
    if (rec.closing) throw new Error(`session is closing: ${sessionId}`);
    if (this.ctx.agents?.get(rec.handle.agent.id) !== rec.handle.agent) {
      throw new Error(`session agent was disposed outside the companion: ${sessionId}`);
    }
  }

  async #resolveCwd(rawCwd) {
    const target = typeof rawCwd === "string" && rawCwd.length > 0 ? resolve(rawCwd) : this.defaultCwd;
    const fs = this.ctx.get("fs");
    if (fs && typeof fs.resolve === "function" && typeof fs.processPath === "function") {
      try {
        return fs.processPath(await fs.resolve(target));
      } catch {
        return target;
      }
    }
    return target;
  }

  async #resolvePresetId(requested) {
    const presets = this.ctx.get("agentPresets");
    if (!presets) return undefined;
    if (requested !== undefined) {
      const resolved = await presets.resolve(requested);
      return resolved?.id ?? requested;
    }
    const resolved = await presets.resolve();
    return resolved?.id;
  }

  async initialize(params) {
    if (params.approvalRequests !== undefined && typeof params.approvalRequests !== "boolean") {
      throw new TypeError("initialize approvalRequests must be a boolean");
    }
    if (
      params.reasoningEffort !== undefined &&
      (typeof params.reasoningEffort !== "string" || params.reasoningEffort.length === 0)
    ) {
      throw new TypeError("initialize reasoningEffort must be a non-empty string");
    }
    if (
      params.maxTokens !== undefined &&
      (!Number.isSafeInteger(params.maxTokens) || params.maxTokens <= 0)
    ) {
      throw new TypeError("initialize maxTokens must be a positive safe integer");
    }

    const cwd = typeof params.cwd === "string" && params.cwd.length > 0 ? resolve(params.cwd) : process.cwd();
    const { provider, model } = params;
    if (typeof provider !== "string" || !provider || typeof model !== "string" || !model) {
      throw new TypeError("initialize requires provider and model");
    }
    const reasoningEffort = params.reasoningEffort;
    const maxTokens = params.maxTokens;

    this.defaultCwd = cwd;
    this.defaultProvider = provider;
    this.defaultModel = model;
    this.defaultReasoningEffort = reasoningEffort;
    this.defaultMaxTokens = maxTokens;
    this.approvalRequests = params.approvalRequests === true;
    this.userQuestionsEnabled = params.capabilities?.userQuestions === true;
    this.initialized = true;

    return {
      serverInfo: { name: "dsh-companion", version: "1.0.0" },
      capabilities: {
        multiSession: true,
        sessionCancel: true,
        sessionClose: true,
        perSessionPreset: true,
        perSessionModel: true,
        perSessionEffort: true,
        perSessionCwd: true,
      },
    };
  }

  async #openSession(sessionId, resume, options = {}) {
    if (this.shuttingDown) throw new Error("companion server is shutting down");
    const pending = this.sessionCreations.get(sessionId);
    if (pending) return pending;

    const creation = this.#createSession(sessionId, resume, options);
    this.sessionCreations.set(sessionId, creation);
    try {
      return await creation;
    } finally {
      this.sessionCreations.delete(sessionId);
    }
  }

  async #createSession(sessionId, resume, options = {}) {
    const permissionMode = options.permissionMode;
    const permissions = permissionMode === undefined ? undefined : this.ctx.get("permissionPresets");
    if (permissionMode !== undefined) {
      if (!permissions) {
        throw new Error("permissionMode requires the permission-presets service");
      }
      permissions.resolve(permissionMode);
    }

    if (resume) {
      const persistence = this.ctx.get("sessionPersistence");
      const stat = persistence ? await persistence.stat(sessionId) : undefined;
      if (stat?.header?.origin === "subagent") {
        throw new Error(
          `subagent session "${sessionId}" cannot be resumed directly; resume its root session instead`,
        );
      }
    }

    const presets = this.ctx.get("agentPresets");
    const presetId = await this.#resolvePresetId(options.agentPreset);
    const reasoningEffort = options.reasoningEffort ?? this.defaultReasoningEffort;
    const maxTokens = options.maxTokens ?? this.defaultMaxTokens;
    const cwd = await this.#resolveCwd(options.cwd);

    const agentOptions = {
      provider: options.provider ?? this.defaultProvider,
      model: options.model ?? this.defaultModel,
      ...(reasoningEffort === undefined ? {} : { reasoningEffort }),
      ...(maxTokens === undefined ? {} : { maxTokens }),
    };

    const llm = this.ctx.get("llm");
    if (typeof llm?.resolveCallConfig === "function") {
      await llm.resolveCallConfig({ ...agentOptions });
    }
    const meta = presetId === undefined ? { cwd } : { cwd, agentPreset: presetId };
    const handle = await (resume
      ? this.ctx.agents.resume({
          resumeSessionId: sessionId,
          agentOptions,
          setup: async (agentCtx, agent) => {
            const targetPreset = options.agentPreset ?? presets?.presetForSession?.(agent.session) ?? presetId;
            if (presets) await presets.mount(agentCtx, targetPreset);
            if (permissionMode !== undefined && permissions) {
              permissions.set(agent.session, permissionMode);
            }
            if (agent.model && typeof agent.model.select === "function") {
              const previous = agent.model.current?.();
              const selection = { ...agentOptions };
              if (
                selection.reasoningEffort === undefined &&
                previous !== undefined &&
                previous.provider === selection.provider &&
                previous.model === selection.model &&
                previous.reasoningEffort !== undefined
              ) {
                selection.reasoningEffort = previous.reasoningEffort;
              }
              agent.model.select(selection);
            }
          },
        })
      : this.ctx.agents.create({
          sessionId,
          meta,
          agentOptions,
          setup: async (agentCtx, agent) => {
            if (presets) await presets.mount(agentCtx, presetId);
            if (permissionMode !== undefined && permissions && agent?.session) {
              permissions.set(agent.session, permissionMode);
            }
          },
        }));

    if (options.cwd !== undefined) {
      const wd = this.ctx.get("workingDirectory");
      if (wd && typeof wd.set === "function") {
        try {
          const cur = typeof wd.ensure === "function" ? await wd.ensure(handle.agent) : undefined;
          if (cur !== cwd) await wd.set(handle.agent, cwd);
        } catch {
          // Best effort when cwd already matches session origin.
        }
      }
    }

    const rec = {
      handle,
      failure: undefined,
      closing: false,
      agentPreset: presetId,
      provider: agentOptions.provider,
      model: agentOptions.model,
      reasoningEffort,
      permissionMode,
      cwd,
    };
    this.sessions.set(sessionId, rec);
    return rec;
  }

  async #getOrCreateSession(sessionId, options = {}) {
    if (this.shuttingDown) throw new Error("companion server is shutting down");
    const existing = this.sessions.get(sessionId);
    if (existing && !existing.closing) return existing;
    const pending = this.sessionCreations.get(sessionId);
    if (pending) return pending;
    return this.#openSession(sessionId, false, options);
  }

  async #applySessionUpdates(rec, options = {}) {
    const agent = rec.handle.agent;
    if ((options.provider !== undefined && options.provider !== rec.provider) ||
        (options.model !== undefined && options.model !== rec.model)) {
      throw new Error("Cannot switch provider or model in an existing session");
    }
    if (options.reasoningEffort !== undefined && options.reasoningEffort !== rec.reasoningEffort) {
      if (agent.model && typeof agent.model.select === "function") {
        agent.model.select({
          provider: rec.provider,
          model: rec.model,
          reasoningEffort: options.reasoningEffort,
          ...(this.defaultMaxTokens === undefined ? {} : { maxTokens: this.defaultMaxTokens }),
        });
      }
      rec.reasoningEffort = options.reasoningEffort;
    }
    if (options.permissionMode !== undefined && options.permissionMode !== rec.permissionMode) {
      const permissions = this.ctx.get("permissionPresets");
      if (permissions) {
        permissions.resolve(options.permissionMode);
        permissions.set(agent.session, options.permissionMode);
      }
      rec.permissionMode = options.permissionMode;
    }
    if (options.cwd !== undefined) {
      const resolvedCwd = await this.#resolveCwd(options.cwd);
      if (resolvedCwd !== rec.cwd) {
        const wd = this.ctx.get("workingDirectory");
        if (wd && typeof wd.set === "function") {
          await wd.set(agent, resolvedCwd);
        }
        rec.cwd = resolvedCwd;
      }
    }
  }

  async prompt(params) {
    if (!this.initialized) throw new Error("companion server is not initialized");
    const sessionId = params.sessionId;
    if (typeof sessionId !== "string" || sessionId.length === 0) {
      throw new TypeError("session/prompt requires a non-empty sessionId");
    }
    if (!Array.isArray(params.contentBlocks) || params.contentBlocks.length === 0) {
      throw new TypeError("session/prompt requires a non-empty contentBlocks array");
    }
    const options = {
      agentPreset: params.agentPreset,
      provider: params.provider,
      model: params.model,
      reasoningEffort: params.reasoningEffort,
      permissionMode: params.permissionMode,
      cwd: params.cwd,
    };
    const existed = this.sessions.has(sessionId) || this.sessionCreations.has(sessionId);
    const rec = await this.#getOrCreateSession(sessionId, options);
    this.lifetime.signal.throwIfAborted();
    this.#assertLiveAgent(rec, sessionId);
    if (existed) {
      await this.#applySessionUpdates(rec, options);
    }
    const message = makeUserMessage(params.contentBlocks);
    rec.handle.agent.followup(message);
    return { messageId: message.id };
  }

  async resume(params) {
    if (!this.initialized) throw new Error("companion server is not initialized");
    if (this.shuttingDown) throw new Error("companion server is shutting down");
    const sessionId = params.sessionId;
    if (typeof sessionId !== "string" || sessionId.length === 0) {
      throw new TypeError("session/resume requires a non-empty sessionId string");
    }
    if (this.sessions.has(sessionId) || this.sessionCreations.has(sessionId)) {
      throw new Error(`SDK session is already open or opening: ${sessionId}`);
    }
    await this.#openSession(sessionId, true, {
      agentPreset: params.agentPreset,
      provider: params.provider,
      model: params.model,
      reasoningEffort: params.reasoningEffort,
      permissionMode: params.permissionMode,
      cwd: params.cwd,
    });
    return {};
  }

  async wait(params) {
    if (!this.initialized) throw new Error("companion server is not initialized");
    const sessionId = params.sessionId;
    if (typeof sessionId !== "string" || sessionId.length === 0) {
      throw new TypeError("session/wait requires a sessionId string");
    }
    const rec = this.sessions.get(sessionId);
    if (!rec) throw new Error(`unknown SDK session: ${sessionId}`);
    const agent = rec.handle.agent;
    const subagents = this.ctx.get("subagents");
    while (true) {
      if (rec.closing) return { closed: true };
      this.#assertLiveAgent(rec, sessionId);
      await agent.whenIdle();
      if (rec.closing) return { closed: true };
      const idleSeq = agent.session.seq;
      const children = await subagents?.waitForTreeWork?.(agent);
      if (rec.closing) return { closed: true };
      this.#assertLiveAgent(rec, sessionId);
      if (!children && agent.status === "idle" && agent.session.seq === idleSeq) {
        if (rec.failure !== undefined) throw rec.failure.error;
        return {};
      }
    }
  }

  async query(params) {
    if (!this.initialized) throw new Error("companion server is not initialized");
    if (this.shuttingDown) throw new Error("companion server is shutting down");
    const sessionId = params.sessionId;
    if (typeof sessionId !== "string" || sessionId.length === 0) {
      throw new TypeError("session/query requires a non-empty sessionId");
    }
    if (!Array.isArray(params.contentBlocks) || params.contentBlocks.length === 0) {
      throw new TypeError("session/query requires a non-empty contentBlocks array");
    }
    const textBlock = params.contentBlocks.find((b) => b && b.type === "text" && typeof b.text === "string");
    const line = textBlock ? textBlock.text.trim() : "";
    if (!line.startsWith("/")) {
      return {
        kind: "prompt",
        ...(await this.prompt(params)),
      };
    }
    const commands = this.ctx.get("commands");
    if (!commands || typeof commands.execute !== "function") {
      throw new Error("commands service is unavailable in this dsh profile");
    }
    const rec = this.sessions.get(sessionId);
    if (!rec) {
      throw new Error(`unknown SDK session for command: ${sessionId}`);
    }
    this.#assertLiveAgent(rec, sessionId);
    if (typeof commands.list === "function") {
      const available = commands.list(rec.handle.agent);
      const cmdName = line.slice(1).split(/\s+/u, 1)[0];
      const hasMatch = Array.isArray(available)
        ? available.some((d) => d && (d.name === cmdName || (Array.isArray(d.aliases) && d.aliases.includes(cmdName))))
        : true;
      if (!hasMatch) {
        throw new Error(`command "${line}" is not registered on session ${sessionId}`);
      }
    }
    const execution = await commands.execute(rec.handle.agent, line, [], this.lifetime.signal);
    if (execution === undefined) {
      throw new Error(`command "${line}" is unavailable in this dsh profile`);
    }
    return { kind: "command", execution };
  }

  async cancel(params) {
    const sessionId = params.sessionId;
    if (typeof sessionId !== "string" || sessionId.length === 0) {
      throw new TypeError("session/cancel requires a non-empty sessionId");
    }
    const rec = this.sessions.get(sessionId);
    if (!rec) return { cancelled: false };
    const agent = rec.handle.agent;
    if (typeof agent.cancel !== "function") return { cancelled: false };
    try {
      agent.cancel(makeCancelCause("cancelled by user"));
    } catch {
      try {
        agent.cancel();
      } catch {
        return { cancelled: false };
      }
    }
    return { cancelled: true };
  }

  async close(params) {
    const sessionId = params.sessionId;
    if (typeof sessionId !== "string" || sessionId.length === 0) {
      throw new TypeError("session/close requires a non-empty sessionId");
    }
    const rec = this.sessions.get(sessionId);
    if (!rec) return { closed: false };
    rec.closing = true;
    this.sessions.delete(sessionId);
    const agent = rec.handle.agent;
    if (typeof agent.cancel === "function") {
      try {
        agent.cancel(makeCancelCause("session closed"));
      } catch {
        // ignore
      }
    }
    try {
      await this.ctx.get("subagents")?.drainDescendants?.([agent]);
    } catch {
      // ignore
    }
    try {
      await rec.handle.dispose();
    } catch {
      // ignore
    }
    return { closed: true };
  }

  async shutdown() {
    this.shutdownTask ??= this.#performShutdown();
    return this.shutdownTask;
  }

  async #performShutdown() {
    this.shuttingDown = true;
    this.lifetime.abort(new Error("companion server is shutting down"));
    await Promise.allSettled([...this.sessionCreations.values()]);
    this.sessionCreations.clear();
    const records = [...this.sessions.values()];
    this.sessions.clear();
    while (this.disposers.length > 0) {
      try {
        this.disposers.pop()?.();
      } catch {
        // ignore
      }
    }
    try {
      await this.ctx.get("subagents")?.drainDescendants?.(records.map((r) => r.handle.agent));
    } catch {
      // ignore
    }
    await Promise.allSettled(records.map((r) => Promise.resolve().then(() => r.handle.dispose())));
    return {};
  }

  async handleRequest(method, params) {
    switch (method) {
      case "initialize":
        return this.initialize(params);
      case "session/prompt":
        return this.prompt(params);
      case "session/resume":
        return this.resume(params);
      case "session/wait":
        return this.wait(params);
      case "session/query":
        return this.query(params);
      case "session/cancel":
        return this.cancel(params);
      case "session/close":
        return this.close(params);
      case "shutdown":
        return this.shutdown();
      default:
        throw new Error(`unknown dsh-companion method: ${method}`);
    }
  }
}

export function apply(ctx, config = {}) {
  const input = config?.input ?? process.stdin;
  const output = config?.output ?? process.stdout;
  const exit = config?.exit ?? ((code) => process.exit(code));
  const transport = new StdioJsonRpcTransport(input, output);
  const server = new DshCompanionServer(ctx, transport);

  ctx.provide("sdkSessionActivation", { ready: true });

  let exitTask;
  const disposeAndExit = () => {
    exitTask ??= (async () => {
      await Promise.allSettled([transport.flush()]);
      try {
        const rootFiber = ctx.root?.fiber;
        if (rootFiber?.dispose) await Promise.allSettled([rootFiber.dispose()]);
      } catch {
        // ignore
      }
      exit(0);
    })();
    return exitTask;
  };

  transport.onRequest(async (method, params) => {
    if (method === "initialize") {
      await ctx.get("loader")?.await?.();
    }
    const result = await server.handleRequest(method, params);
    if (method === "shutdown") {
      setImmediate(() => {
        void disposeAndExit();
      });
    }
    return result;
  });

  ctx.effect(() => {
    transport.start();
    return async () => {
      await server.shutdown();
      transport.close();
    };
  }, "dsh-companion.serve");
}
