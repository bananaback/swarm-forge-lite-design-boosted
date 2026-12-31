// Shared contracts for the Swarm Taskboard React UI (v2). Locked by orion.

export interface OperatorInfo {
  name: string;
  role: string;
  color?: string;
}

export interface SwarmSummary {
  id: string;
  title: string;
  updatedAt: string;
  headSeq: number;
  workingCount: number;
  totalWorkers: number;
}

export interface SwarmsResponse {
  activeSwarmId: string | null;
  swarms: SwarmSummary[];
}

export interface ChannelInfo {
  name: string;
  topic?: string;
  creator?: string;
  createdAt?: string;
  archived?: boolean;
  subscribers?: string[];
}

export interface Mentions {
  all?: boolean;
  coordinator?: boolean;
  users?: string[];
  groups?: string[];
  channels?: string[];
}

export interface PostAttachment {
  id: string;
  filename: string;
  mediaType: string;
  size: number;
  url: string;
}

export interface Post {
  seq: number;
  timestamp: string;
  from: string;
  channel: string;
  text: string;
  hop?: number;
  mentions?: Mentions;
  attachments?: PostAttachment[];
  [key: string]: unknown;
}

export interface UsageInfo {
  inputTokens?: number | null;
  outputTokens?: number | null;
  totalTokens?: number | null;
  cacheReadTokens?: number | null;
  cacheWriteTokens?: number | null;
  reasoningTokens?: number | null;
}

export interface DshStats {
  [key: string]: unknown;
}

export interface StandbyInfo {
  note?: string;
  since?: string;
}

export interface WorkerInfo {
  name: string;
  role: string;
  wbId?: string | null;
  state: "working" | "waiting" | "stopped" | "error" | "killed" | string;
  model: string;
  branch?: string | null;
  workspaceMode?: string;
  turnCount?: number;
  stepCount?: number;
  lastTool?: string | null;
  lastError?: string | null;
  lastSeenSeq?: number;
  usage?: UsageInfo | null;
  ttftMs?: number | null;
  tokPerSec?: number | null;
  dshStats?: DshStats | null;
  currentRunStartedAt?: string | null;
  standby?: StandbyInfo | null;
  createdAt?: string | null;
}

export interface ResourceInfo {
  id: string;
  kind: string;
  label?: string;
  holder?: string | null;
  task?: string;
  acquiredAt?: string | null;
  etaSec?: number | null;
  heldSec?: number | null;
  autoHeld?: boolean;
  queue?: Array<{ worker?: string; task?: string; priority?: string; since?: string } | string>;
  [key: string]: unknown;
}

export interface ActivityInfo {
  worker?: string;
  kind?: string;
  task?: string;
  command?: string;
  since?: string;
  [key: string]: unknown;
}

export interface TimerInfo {
  id?: string;
  worker?: string;
  dueAt?: string;
  message?: string;
  [key: string]: unknown;
}

export interface SwarmData {
  id: string;
  title: string;
  cwd?: string;
  updatedAt?: string;
  headSeq: number;
  channels: ChannelInfo[];
  resources: ResourceInfo[];
  activity: ActivityInfo[];
  timers: TimerInfo[];
  posts: Post[];
  workers: WorkerInfo[];
  operator?: OperatorInfo;
}

export interface StreamMeta {
  workers: WorkerInfo[];
  channels: ChannelInfo[];
  resources: ResourceInfo[];
  activity: ActivityInfo[];
  timers: TimerInfo[];
  title: string;
  headSeq: number;
}

export interface WorkerEvent {
  type?: string;
  ts?: string;
  turn?: number;
  step?: number;
  tool?: string;
  input?: Record<string, unknown>;
  result?: unknown;
  output?: unknown;
  content?: unknown;
  stdout?: string;
  stderr?: string;
  text?: string;
  message?: string;
  error?: string;
  status?: string;
  [key: string]: unknown;
}

export interface BootInfo {
  defaultWorker: string | null;
  operator: OperatorInfo;
  version: string;
}

export interface PostResponse {
  ok: boolean;
  from?: string;
  operator?: OperatorInfo;
  post?: Post;
  woken?: string[];
  queued?: string[];
  error?: string;
}

export interface PromptResponse {
  swarm?: string;
  worker?: string;
  prompt?: string;
  operatorOnly?: boolean;
  error?: string;
}

export interface FileRoot {
  name: string;
  path: string;
}

export interface FileEntry {
  name: string;
  path: string;
  type: "dir" | "file";
  size?: number | null;
  mtime?: string;
}

export interface FilesListResponse {
  path: string;
  parent: string | null;
  roots: FileRoot[];
  entries: FileEntry[];
  truncated: boolean;
  error?: string;
}

export interface FileStat {
  path: string;
  name: string;
  size: number;
  mtime: string;
  mtimeMs: number;
  exists: boolean;
  error?: string;
}

export interface FileReadResponse extends FileStat {
  binary: boolean;
  content: string;
  truncated: boolean;
  markdown: boolean;
  language: string;
}

// ---- Providers & Models (watch board overlay API) --------------------------

export type ModelInputModality = "text" | "image";

export interface ProviderModelEntry {
  id: string;
  name?: string | null;
  contextWindow?: number | null;
  maxTokens?: number | null;
  efforts?: string[];
  /** dsh pi-ai model input modalities (["text"] | ["text","image"]). */
  input?: ModelInputModality[] | null;
}

export interface ProviderCatalogEntry {
  id: string;
  displayName?: string;
  api?: string;
  baseURL?: string;
  apiKeyEnv?: string;
  reasoning?: string;
  source?: string;
  overridden?: boolean;
  models: ProviderModelEntry[];
}

/** Overlay provider entry (safe, whitelisted keys only; never contains secrets). */
export interface OverlayProviderConfig {
  displayName?: string;
  api?: string;
  baseURL?: string;
  apiKeyEnv?: string;
  reasoning?: string;
  models: ProviderModelEntry[];
}

export interface DefaultModelInfo {
  provider: string;
  model: string;
  reasoningEffort?: string;
  spec?: string;
  profile?: string;
}

export interface CatalogModelEntry {
  id: string;
  provider: string;
  model: string;
  name: string;
  contextWindow?: number | null;
  maxTokens?: number | null;
  efforts?: string[];
  input?: ModelInputModality[] | null;
  sourceProfile?: string;
}

export interface WorkerModelAssignment {
  name: string;
  model: string;
  state?: string;
  role?: string;
  backend?: string;
}

export interface FieldErrorInfo {
  path?: string;
  message: string;
}

export interface ModelsOverlayView {
  providers?: Record<string, OverlayProviderConfig>;
  defaultModel?: DefaultModelInfo | null;
}

export interface ModelsCatalogResponse {
  ok?: boolean;
  dshHome?: string;
  profilesScanned?: string[];
  defaultModel?: DefaultModelInfo | null;
  models?: CatalogModelEntry[];
  providers?: ProviderCatalogEntry[];
  workers?: WorkerModelAssignment[];
  overlay?: ModelsOverlayView;
  error?: string;
  fieldErrors?: FieldErrorInfo[];
}

export type ModelsConfigRequest =
  | {
      action: "save";
      providers: Record<string, OverlayProviderConfig>;
      defaultModel?: DefaultModelInfo | null;
    }
  | { action: "delete_provider"; provider: string }
  | { action: "reset" };

export interface ModelsConfigResponse extends ModelsCatalogResponse {
  ok: boolean;
  action?: string;
  providerCount?: number;
  modelCount?: number;
  catalog?: ModelsCatalogResponse;
}

export interface ModelsSwitchResponse {
  ok?: boolean;
  switched?: Array<{ name: string; model: string }>;
  resumed?: string[];
  error?: string;
}

export type StreamEventName = "snapshot" | "posts" | "meta" | "worker_init" | "worker_events" | "open" | "error";

export interface StreamHandlers {
  onSnapshot: (swarm: SwarmData) => void;
  onPosts: (payload: { headSeq: number; posts: Post[] }) => void;
  onMeta: (meta: StreamMeta) => void;
  onWorkerInit: (payload: { worker: string; events: WorkerEvent[] }) => void;
  onWorkerEvents: (payload: { worker: string; events: WorkerEvent[] }) => void;
  onStatus?: (connected: boolean, reason?: string) => void;
}
