import * as fs from 'node:fs';
import * as http from 'node:http';
import * as os from 'node:os';
import * as path from 'node:path';
import * as vscode from 'vscode';
import type { ResponsePresentation } from './responsePresentation';
import type { VerificationReply } from './responsePreview';

export type HybridQueryInput = { repository_id: string; question: string; depth: 'quick' | 'standard' | 'deep';
  active_file?: string; cursor?: { line: number; column: number };
  selection?: { start: { line: number; column: number }; end: { line: number; column: number } } };
export type HybridReply = { schema_version: 'hybrid-v1'; status: string; presentation: ResponsePresentation | null;
  navigation_token: string | null; snapshot_id: string | null; error: { message: string } | null;
  session_id?: string | null; memory_status?: string | null; context_status?: string;
  static_response?: { category: string; text: string } | null;
  operations?: { operation_id: string; engine: string; status: string; finding_ids?: string[] }[];
  generations?: { original_orders: number[]; model_status: string; fallback_status: string;
    claim_operation_ids?: Record<string, string[]> }[] };

type HelloResponse = { reply: string };
export type Repository = { id: string; rootPath: string; defaultBranch: string };
export type Job = { id: string; state: 'queued' | 'running' | 'completed' | 'failed'; error: string | null;
  result: { fileCount: number; commitHash: string; branch: string; dirtyFingerprint: string;
    semantic?: { state: string; error: string | null; chunkCount: number };
    docs?: DocsStatus } | null };
export type CodeResult = { entityId: string; path: string; name: string; startLine: number; endLine: number;
  reason: string; classification?: string; confidence?: number; revision: string; sourceHash: string;
  callers: { name: string }[]; tests: { name: string }[]; docSectionId?: string; docKind?: string;
  retrievalMethods?: string[] };
export type AnswerProgress = { type: 'stage'; stage: string } | { type: 'verified_evidence'; sources: { path: string; startLine: number; endLine: number }[] };
export type SearchResult = { results: CodeResult[]; mode: string; warning: string | null; queryHash?: string; answer?: string; answerMode?: string; sessionId?: string; memoryStatus?: string; contextStatus?: string;
  diagnostics?: { requestId: string; model: string | null; route: string; cache: string; timingsMs: Record<string, number>; modelMetrics: Record<string, number | string> } };
export type DocsStatus = { sectionCount: number; currentCount: number; staleCount: number; affectedCount: number; generatedCount: number };
export type DocEvidence = { entityId: string; type: string; path: string; name: string; kind: string;
  relation: string; startLine: number; endLine: number; sourceHash: string | null };
export type DocSection = { repoId: string; sectionId: string; title: string; kind: string;
  contentMarkdown: string; sourceCommit: string | null; generationReason: string; freshness: string;
  generated: boolean; proposedMarkdown: string | null; affectedBy: string[]; evidence: DocEvidence[] };
export type DocList = { repoId: string; sections: { sectionId: string; title: string; kind: string; freshness: string }[];
  status: DocsStatus; snapshotId?: string | null; snapshotFresh?: boolean; lastOutcome?: string | null; lastWarning?: string | null };
export type DocsSyncResult = { repoId: string; snapshotId: string; outcome: 'success' | 'no_changes' | 'partial';
  updated: string[]; removed: string[]; reusedCount: number; pendingCount: number; warning: string | null;
  status: DocsStatus; overview: DocSection | null };

const MAX_RESPONSE_BYTES = 10 * 1024 * 1024;

export class ServerManager implements vscode.Disposable {
  private port: number | undefined;
  private disposed = false;
  private streams = new Set<http.ClientRequest>();

  constructor(
    private readonly output: vscode.OutputChannel,
  ) {}

  private readToken(): string {
    const fromEnv = process.env.CODEMIND_SESSION_TOKEN?.trim();
    if (fromEnv) return fromEnv;
    const base = process.env.CODEMIND_DATA_DIR
      ? path.resolve(process.env.CODEMIND_DATA_DIR.replace(/^~(?=$|[\\/])/, os.homedir()))
      : path.join(os.homedir(), '.codemind', 'data');
    try {
      const token = fs.readFileSync(path.join(base, 'session_token'), 'utf8').trim();
      if (token) return token;
    } catch { /* fall through */ }
    throw new Error('CodeMind AI engine is not running (no session token found). Start it with "python api.py" inside ai-engine/.');
  }

  async start(): Promise<void> {
    if (this.disposed) throw new Error('CodeMind is shutting down.');
    if (this.port) return;
    this.port = Number.parseInt(process.env.CODEMIND_PORT ?? '', 10) || 8000;
    this.output.appendLine(`Using Python AI engine at http://127.0.0.1:${this.port}`);
  }

  async hello(message: string): Promise<string> {
    const result = await this.request<HelloResponse>('POST', '/hello', { message });
    return result.reply;
  }

  async warmChat(): Promise<void> {
    await this.request('POST', '/v1/chat/warm', undefined, 5000);
  }

  async conversationIntent(message: string): Promise<{ handled: boolean; category: string | null; reply: string | null }> {
    return this.request('POST', '/v1/chat/intent', { message });
  }

  async registerRepository(rootPath: string): Promise<Repository> {
    const result = await this.request<{ repository: Repository }>('POST', '/repos/register', { rootPath });
    return result.repository;
  }

  async indexRepository(id: string, full = false): Promise<string> {
    const result = await this.request<{ jobId: string }>('POST', `/repos/${encodeURIComponent(id)}/index${full ? '?full=true' : ''}`);
    return result.jobId;
  }

  async clearRepositoryCache(id: string): Promise<void> {
    await this.request('POST', `/repos/${encodeURIComponent(id)}/cache/clear`);
  }

  async memoryOverview(id: string): Promise<{ sessions: { id: string; summary: string }[]; repeatedQuestions: { question: string; count: number }[]; facts: { id: string; text: string; path: string; current: boolean }[] }> {
    return this.request('GET', `/repos/${encodeURIComponent(id)}/memory`);
  }

  async addMemoryFact(id: string, text: string, filePath: string, sourceHash: string): Promise<void> {
    await this.request('POST', `/repos/${encodeURIComponent(id)}/memory/facts`, { text, path: filePath, sourceHash });
  }

  async deleteMemory(id: string, kind: 'sessions' | 'facts', identifier: string): Promise<void> {
    await this.request('DELETE', `/repos/${encodeURIComponent(id)}/memory/${kind}/${encodeURIComponent(identifier)}`);
  }

  async clearMemory(id: string): Promise<void> {
    await this.request('DELETE', `/repos/${encodeURIComponent(id)}/memory`);
  }

  async preferences(): Promise<{ preferences: { id: number; text: string }[] }> {
    return this.request('GET', '/memory/preferences');
  }

  async addPreference(text: string): Promise<void> {
    await this.request('POST', '/memory/preferences', { text });
  }

  async deletePreference(id: number): Promise<void> {
    await this.request('DELETE', `/memory/preferences/${id}`);
  }

  async refreshRepository(id: string): Promise<string> {
    const result = await this.request<{ jobId: string }>('POST', `/repos/${encodeURIComponent(id)}/refresh`);
    return result.jobId;
  }

  async getJob(id: string): Promise<Job> {
    return this.request<Job>('GET', `/jobs/${encodeURIComponent(id)}`);
  }

  async liveState(id: string): Promise<{ commitHash: string; branch: string;
    storage?: { directory: string; mode: string; snapshotReadOnly: boolean; legacyDataPreserved: boolean;
      snapshotId: string | null; cacheBytes: number };
    synchronization?: { fresh: boolean; state: string; error: string | null; savedFilesOnly: boolean } }> {
    return this.request('GET', `/repos/${encodeURIComponent(id)}/live-state`);
  }

  async search(repoId: string, query: string): Promise<SearchResult> {
    return this.request('POST', '/search/code', { repoId, query, limit: 5 });
  }

  async ask(repoId: string, query: string, sessionId?: string): Promise<SearchResult> {
    return this.request('POST', '/ask', { repoId, query, limit: 5, ...(sessionId ? { sessionId } : {}) }, 180000);
  }

  async askStream(repoId: string, query: string, sessionId: string | undefined,
    progress: (event: AnswerProgress) => void, signal?: AbortSignal): Promise<SearchResult> {
    await this.start();
    if (signal?.aborted) throw new Error('Answer cancelled.');
    const body = JSON.stringify({ repoId, query, limit: 5, ...(sessionId ? { sessionId } : {}) });
    const started = Date.now();
    return new Promise<SearchResult>((resolve, reject) => {
      let settled = false;
      const finish = (error?: Error, result?: SearchResult) => {
        if (settled) return;
        settled = true;
        this.streams.delete(request);
        signal?.removeEventListener('abort', abort);
        if (error) reject(error);
        else if (result) {
          if (result.diagnostics) result.diagnostics.timingsMs.extensionRoundTrip = Date.now() - started;
          resolve(result);
        }
      };
      const request = http.request({ hostname: '127.0.0.1', port: this.port, path: '/ask/stream', method: 'POST', agent: false,
        headers: { 'content-type': 'application/json', 'content-length': Buffer.byteLength(body),
          'x-codemind-session': this.readToken() } }, response => {
        let pending = '', received = 0, final: SearchResult | undefined;
        const ok = response.statusCode === 200;
        response.setEncoding('utf8');
        response.on('data', (chunk: string) => {
          if (settled) return;
          received += Buffer.byteLength(chunk);
          if (received > MAX_RESPONSE_BYTES) { request.destroy(new Error('Local server response was too large.')); return; }
          pending += chunk;
          if (!ok) return;
          try {
            let newline: number;
            while ((newline = pending.indexOf('\n')) >= 0) {
              const line = pending.slice(0, newline); pending = pending.slice(newline + 1);
              if (!line.trim()) continue;
              const event = JSON.parse(line);
              if (final) throw new Error('Unexpected data after final answer.');
              if (event.type === 'final' && event.response && Array.isArray(event.response.results)) final = event.response;
              else if (event.type === 'error') throw new Error(typeof event.message === 'string' ? event.message : 'Answer failed.');
              else if (event.type === 'stage' && typeof event.stage === 'string') progress(event);
              else if (event.type === 'verified_evidence' && Array.isArray(event.sources) && event.sources.every((s: { path?: unknown; startLine?: unknown; endLine?: unknown }) =>
                typeof s.path === 'string' && Number.isInteger(s.startLine) && Number.isInteger(s.endLine))) progress(event);
              else throw new Error('Invalid answer progress event.');
            }
          } catch (error) {
            const failure = error instanceof Error ? error : new Error('Invalid answer stream.');
            finish(failure);
            request.destroy();
          }
        });
        response.on('error', error => finish(error));
        response.on('close', () => { if (!response.complete) finish(new Error('Local server closed the connection early.')); });
        response.on('end', () => {
          if (settled) return;
          if (response.statusCode === 404) {
            // Old engines do not have this route; a 404 never started generation.
            finish(new Error('Answer streaming is unavailable. Restart the CodeMind engine.'));
            return;
          }
          if (!ok) {
            try { const value = JSON.parse(pending); finish(new Error(value.error || value.detail || 'Answer request failed.')); }
            catch { finish(new Error('Answer request failed.')); }
          } else if (pending.trim() || !final) finish(new Error('Local server returned an incomplete answer stream.'));
          else finish(undefined, final);
        });
      });
      const abort = () => request.destroy(new Error('Answer cancelled.'));
      this.streams.add(request);
      signal?.addEventListener('abort', abort, { once: true });
      if (signal?.aborted) abort();
      request.on('error', error => finish(error));
      request.setTimeout(180000, () => request.destroy(new Error('Local server did not respond.')));
      request.end(body);
    });
  }

  async closeChat(repoId: string, sessionId: string): Promise<void> {
    await this.request('DELETE', `/repos/${encodeURIComponent(repoId)}/chat/${encodeURIComponent(sessionId)}`);
  }

  async hybridQuery(query: HybridQueryInput, allowGeneration: boolean, previousAnswerToken?: string, sessionId?: string): Promise<HybridReply> {
    return this.request('POST', '/v1/hybrid/query', { query, allow_generation: allowGeneration,
      ...(previousAnswerToken ? { previous_answer_token: previousAnswerToken } : {}), ...(sessionId ? { session_id: sessionId } : {}) });
  }

  async hybridReadiness(repoId: string): Promise<{ enabled: boolean; snapshot_ready: boolean; legacy_available: boolean }> {
    return this.request('GET', `/v1/hybrid/readiness?repoId=${encodeURIComponent(repoId)}`);
  }

  async hybridPresentation(repository_id: string, navigation_token: string, depth: string): Promise<VerificationReply> {
    return this.request('POST', '/v1/hybrid/presentation', { repository_id, navigation_token, depth });
  }

  async hybridSource(repository_id: string, navigation_token: string, reference: string, depth: string): Promise<VerificationReply> {
    return this.request('POST', '/v1/hybrid/source', { repository_id, navigation_token, reference, depth });
  }

  async reuse(repoId: string, input: { query: string } | { entityId: string }): Promise<SearchResult> {
    return this.request('POST', '/analysis/reuse', { repoId, ...input, limit: 3 });
  }

  async feedback(repoId: string, queryHash: string, entityId: string, decision: 'use' | 'ignore'): Promise<void> {
    await this.request('POST', '/analysis/reuse/feedback', { repoId, queryHash, entityId, decision });
  }

  async docsOverview(repoId: string): Promise<DocSection | null> {
    try { return await this.request('GET', `/docs/overview?repoId=${encodeURIComponent(repoId)}`, undefined, 90000, true); }
    catch (error) { if (error instanceof Error && /Documentation not found/.test(error.message)) return null; throw error; }
  }

  async docSection(repoId: string, sectionId: string): Promise<DocSection> {
    return this.request('GET', `/docs/section/${encodeURIComponent(sectionId)}?repoId=${encodeURIComponent(repoId)}`);
  }

  async docSections(repoId: string): Promise<DocList> {
    return this.request('GET', `/docs/sections?repoId=${encodeURIComponent(repoId)}`);
  }

  async staleDocs(repoId: string): Promise<{ repoId: string; sections: DocSection[]; status: DocsStatus }> {
    return this.request('GET', `/docs/stale?repoId=${encodeURIComponent(repoId)}`);
  }

  async syncDocs(repoId: string, mode: 'baseline' | 'incremental'): Promise<DocsSyncResult> {
    return this.request('POST', '/docs/sync', { repoId, mode }, 600000);
  }

  private async request<T>(method: 'GET' | 'POST' | 'DELETE', requestPath: string, payload?: unknown,
    timeoutMs = 90000, allowNull = false): Promise<T> {
    await this.start();
    if (!this.port) throw new Error('Local server is unavailable.');
    const token = this.readToken();

    const body = payload === undefined ? undefined : JSON.stringify(payload);
    const port = this.port;
    return new Promise<T>((resolve, reject) => {
      const request = http.request({
        hostname: '127.0.0.1',
        port,
        path: requestPath,
        method,
        headers: {
          'content-type': 'application/json',
          ...(body === undefined ? {} : { 'content-length': Buffer.byteLength(body) }),
          'x-codemind-session': token,
        },
      }, (response) => {
        const chunks: Buffer[] = [];
        let received = 0;
        response.on('data', (chunk: Buffer) => {
          received += chunk.length;
          if (received > MAX_RESPONSE_BYTES) { request.destroy(new Error('Local server response was too large.')); return; }
          chunks.push(chunk);
        });
        response.on('error', reject);
        response.on('close', () => { if (!response.complete) reject(new Error('Local server closed the connection early.')); });
        response.on('end', () => {
          try {
            const result = JSON.parse(Buffer.concat(chunks).toString()) as T & { error?: string; detail?: string };
            if (!response.statusCode || response.statusCode < 200 || response.statusCode >= 300) {
              const detail = result && typeof result === 'object' && !Array.isArray(result)
                ? (result.error ?? result.detail) : undefined;
              reject(new Error(typeof detail === 'string' ? detail : `Server returned ${response.statusCode}.`));
              return;
            }
            if (result === null && allowNull) { resolve(result); return; }
            if (result === null || typeof result !== 'object' || Array.isArray(result)) throw new Error('Invalid response envelope');
            resolve(result);
          } catch {
            reject(new Error('Local server returned an invalid response.'));
          }
        });
      });
      request.setTimeout(timeoutMs, () => request.destroy(new Error('Local server did not respond.')));
      request.on('error', (error: NodeJS.ErrnoException) => reject(error.code === 'ECONNREFUSED'
        ? new Error(`CodeMind AI engine is not running on 127.0.0.1:${port}. Start it with "python api.py" inside ai-engine/.`)
        : error));
      request.end(body);
    });
  }

  dispose(): void {
    this.disposed = true;
    for (const request of this.streams) request.destroy(new Error('CodeMind is shutting down.'));
    this.streams.clear();
    this.port = undefined;
  }
}
