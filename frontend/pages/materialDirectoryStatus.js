// Folder pages own ordering and pagination. Refresh only the affected paths,
// including a pending deletion whose original has already left the folder.
const retryDelay = 15000;
const states = new Set(["eligible", "registered", "waiting", "failed", "review"]);
const retryable = file => file.registrationStatus === "waiting" || file.retryable === true || file.statusOutdated;

function readChanges(requested, response) {
  if (!Array.isArray(response?.files) || !Array.isArray(response?.missingPaths) || !Array.isArray(response.unavailablePaths ?? [])) throw new Error();
  const remaining = new Map(requested.map(file => [file.path,file]));
  const changes = new Map();
  for (const file of response.files) {
    if (!remaining.delete(file.path) || typeof file.generation !== "string" || !/^\d+$/.test(file.generation)
        || !states.has(file.registrationStatus) || file.name !== file.path.split("/").pop()) throw new Error();
    changes.set(file.path, file);
  }
  for (const path of response.missingPaths) {
    if (!remaining.delete(path)) throw new Error();
    changes.set(path, null);
  }
  for (const path of response.unavailablePaths ?? []) {
    const file = remaining.get(path);
    if (!file) throw new Error();
    changes.set(path, {...file,statusOutdated:true});
    remaining.delete(path);
  }
  if (remaining.size) throw new Error();
  return changes;
}

export class MaterialDirectoryStatus {
  constructor(parent, {rows, ready, read, merge}) {
    this.rows = rows;
    this.ready = ready;
    this.read = read;
    this.merge = merge;
    this.controller = new AbortController();
    this.signal = AbortSignal.any([parent, this.controller.signal]);
    this.dirty = new Set();
    this.unlisted = new Map();
    this.delay = retryDelay;
    this.running = false;
    this.signal.addEventListener("abort", () => clearTimeout(this.timer), {once:true});
    document.addEventListener("visibilitychange", () => this.schedule(), {signal:this.signal});
  }

  close() { this.controller.abort(); }

  invalidate(files) {
    const affected = new Set(files.map(file => file.path));
    const visible = new Set(this.rows().map(row => row.path));
    for (const file of files) {
      if (!visible.has(file.path) && file.approvedGeneration) this.unlisted.set(file.path, file.approvedGeneration);
    }
    for (const path of affected) this.dirty.add(path);
    const changes = new Map(this.rows().filter(row => affected.has(row.path) && ["eligible","registered"].includes(row.registrationStatus))
      .map(row => [row.path, {...row, statusOutdated:true}]));
    if (changes.size) this.merge(changes);
    this.delay = retryDelay;
    this.schedule();
  }

  schedule() {
    clearTimeout(this.timer);
    if (document.hidden || this.signal.aborted || this.running || !this.ready()) return;
    const rows = this.rows();
    const urgent = rows.some(row => this.dirty.has(row.path)) || [...this.unlisted.keys()].some(path => this.dirty.has(path));
    if (urgent || this.unlisted.size || rows.some(retryable)) this.timer = setTimeout(() => void this.check(), urgent ? 0 : this.delay);
  }

  async check() {
    if (this.signal.aborted || document.hidden || this.running || !this.ready()) return;
    this.running = true;
    const rows = this.rows().filter(row => this.dirty.has(row.path) || retryable(row));
    const visible = new Set(rows.map(row => row.path));
    for (const [path,generation] of this.unlisted) {
      if (!visible.has(path)) rows.push({path,generation});
    }
    this.dirty.clear();
    try {
      for (let start = 0; start < rows.length; start += 100) {
        const files = rows.slice(start, start + 100);
        try {
          const versions = files.map(({path,generation}) => ({path,generation}));
          const changes = readChanges(files, await this.read(versions, this.signal));
          if (this.signal.aborted) return;
          for (const path of this.dirty) changes.delete(path);
          for (const [path, next] of changes) {
            if (!this.unlisted.has(path)) continue;
            if (next?.statusOutdated && !next.name) changes.delete(path);
            else this.unlisted.delete(path);
          }
          if (changes.size) this.merge(changes);
        } catch {
          if (this.signal.aborted) return;
          const paths = new Set(files.map(file => file.path));
          this.merge(new Map(this.rows().filter(row => paths.has(row.path)).map(row => [row.path,{...row,statusOutdated:true}])));
        }
      }
    } finally {
      this.running = false;
      this.delay = Math.min(this.delay * 2, 60000);
      this.schedule();
    }
  }
}
