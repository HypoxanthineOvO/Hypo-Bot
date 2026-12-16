import { randomUUID } from "node:crypto";
import {
  closeSync, constants, fstatSync, lstatSync, mkdirSync, mkdtempSync, openSync, readFileSync, readdirSync,
  readlinkSync, readSync, realpathSync, renameSync, rmdirSync, rmSync, symlinkSync, unlinkSync, writeFileSync,
} from "node:fs";
import { homedir } from "node:os";
import { dirname, isAbsolute, join, parse as parsePath, relative, resolve, sep } from "node:path";
import { parseDocument } from "yaml";

const NAME = /^[a-z0-9][a-z0-9_-]{0,63}$/;
const VERSION = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
const ARCHIVE = /^\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-\d{3}Z-[a-f0-9]{8}-([a-z0-9][a-z0-9_-]{0,63})$/;
const HEADER_LIMIT = 64 * 1024;
const ARCHIVE_MANIFEST = ".archive.json";

export class DynamicSkillError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export interface DynamicSkillIndex {
  name: string;
  description: string;
  version: string;
  last_used_at: string | null;
  use_count: number;
  skill_dir: string;
}

interface DynamicSkillMeta {
  current_version: string;
  previous_version: string | null;
  updated_at: string;
  last_used_at: string | null;
  use_count: number;
  source: string;
}

export function validateSkillName(name: unknown): name is string {
  return typeof name === "string" && NAME.test(name);
}

function inside(root: string, path: string): boolean {
  const local = relative(root, path);
  return local !== ".." && !local.startsWith(".." + sep) && !isAbsolute(local);
}

function missing(error: unknown): boolean {
  return (error as NodeJS.ErrnoException).code === "ENOENT";
}

function info(path: string) {
  return lstatSync(path, { throwIfNoEntry: false });
}

export function assertDynamicSkillsRoot(root: string, publicRoot?: string): string {
  if (!root) throw new DynamicSkillError(400, "Dynamic skill directory is empty");
  const path = resolve(root);
  const protectedRoots = [
    join(homedir(), ".agents", "skills"),
    join(homedir(), "Workspace", "Hypo", "Hypo-Skills"),
  ];
  if (publicRoot) protectedRoots.push(resolve(publicRoot));
  if (/(?:^|\/)Hypo-Skills(?:\/|$)|(?:^|\/)\.agents\/skills(?:\/|$)/.test(path) ||
      protectedRoots.some(other => inside(other, path) || inside(path, other))) {
    throw new DynamicSkillError(400, "Dynamic skill directory overlaps a protected directory");
  }
  let existing = parsePath(path).root;
  for (const part of relative(existing, path).split(sep)) {
    existing = join(existing, part);
    const entry = info(existing);
    if (!entry) break;
    if (!entry.isDirectory()) {
      throw new DynamicSkillError(400, "Dynamic skill directory cannot use symlinks or non-directories");
    }
  }
  return path;
}

function header(content: string): string | undefined {
  const opening = /^\uFEFF?---[ \t]*\r?\n/.exec(content);
  if (!opening) return;
  const rest = content.slice(opening[0].length);
  const closing = /(?<=^|\n)---[ \t]*(?:\r?\n|(?![\s\S]))/.exec(rest);
  if (closing && Buffer.byteLength(content.slice(0, opening[0].length + closing.index + closing[0].length)) <= HEADER_LIMIT) {
    return rest.slice(0, closing.index);
  }
}

export function validateSkillMarkdown(content: string, expectedName: string) {
  if (!validateSkillName(expectedName)) throw new DynamicSkillError(400, "Invalid dynamic skill name");
  const yaml = header(content);
  if (!yaml) throw new DynamicSkillError(400, "SKILL.md requires YAML frontmatter");
  let fields: Record<string, unknown> | null;
  try {
    const document = parseDocument(yaml, { merge: false });
    if (document.errors.length || document.warnings.length) throw new Error();
    fields = document.toJS({ maxAliasCount: 0 });
  } catch {
    throw new DynamicSkillError(400, "Invalid SKILL.md YAML frontmatter");
  }
  if (fields?.name !== expectedName || typeof fields.description !== "string" || !fields.description.trim()) {
    throw new DynamicSkillError(400, "SKILL.md requires a matching name and a description");
  }
  return {
    name: expectedName,
    description: fields.description.trim().replace(/\s+/g, " "),
    disableModelInvocation: fields["disable-model-invocation"] === true,
  };
}

function regularFile<T>(path: string, read: (fd: number) => T): T {
  if (!info(path)?.isFile()) throw new DynamicSkillError(409, "Invalid dynamic skill file");
  const fd = openSync(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const entry = fstatSync(fd);
    if (!entry.isFile() || entry.nlink !== 1) throw new DynamicSkillError(409, "Invalid dynamic skill file");
    return read(fd);
  } finally {
    closeSync(fd);
  }
}

function readHeader(path: string): string {
  return regularFile(path, fd => {
    const buffer = Buffer.alloc(HEADER_LIMIT + 1);
    let size = 0;
    while (size < buffer.length) {
      const count = readSync(fd, buffer, size, Math.min(4096, buffer.length - size), null);
      if (!count) break;
      size += count;
      // An incomplete last line may begin with a closing delimiter.
      const end = buffer.lastIndexOf(10, size - 1);
      if (end >= 0) {
        const content = buffer.toString("utf8", 0, end + 1);
        if (header(content) !== undefined) return content;
      }
    }
    return buffer.toString("utf8", 0, size);
  });
}

function requireDir(path: string): void {
  const entry = info(path);
  if (!entry) throw new DynamicSkillError(404, "Dynamic skill directory not found");
  if (!entry.isDirectory()) throw new DynamicSkillError(409, "Invalid dynamic skill directory");
}

function makeDir(path: string): void {
  try {
    mkdirSync(path, { mode: 0o700 });
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "EEXIST") throw error;
  }
  requireDir(path);
}

function skillPath(root: string, name: string): string {
  if (!validateSkillName(name)) throw new DynamicSkillError(400, "Invalid dynamic skill name");
  return join(root, name);
}

function currentVersion(skill: string): string | undefined {
  requireDir(skill);
  const path = join(skill, "current");
  const pointer = info(path);
  if (!pointer) return;
  if (!pointer.isSymbolicLink()) throw new DynamicSkillError(409, "Invalid dynamic skill current pointer");
  const target = readlinkSync(path);
  const version = target.slice("versions/".length);
  if (!target.startsWith("versions/") || !VERSION.test(version)) {
    throw new DynamicSkillError(409, "Invalid dynamic skill current target");
  }
  return version;
}

function versionPath(skill: string, version: string): string {
  if (!VERSION.test(version)) throw new DynamicSkillError(400, "Invalid dynamic skill version");
  const versions = join(skill, "versions");
  const dir = join(versions, version);
  requireDir(versions);
  requireDir(dir);
  if (realpathSync(dir) !== dir) throw new DynamicSkillError(409, "Dynamic skill version escapes its directory");
  return dir;
}

function jsonFile(path: string): Record<string, unknown> {
  if (!info(path)) return {};
  const raw = regularFile(path, fd => readFileSync(fd, "utf8"));
  try {
    const data = JSON.parse(raw);
    if (data && typeof data === "object" && !Array.isArray(data)) return data;
  } catch (error) {
    if (!(error instanceof SyntaxError)) throw error;
  }
  throw new DynamicSkillError(409, "Invalid dynamic skill metadata");
}

function readMeta(skill: string) {
  let data: Record<string, unknown> = {};
  try {
    data = jsonFile(join(skill, "meta.json"));
  } catch (error) {
    if (!(error instanceof DynamicSkillError) && !missing(error)) throw error;
  }
  return {
    current_version: typeof data.current_version === "string" && VERSION.test(data.current_version) ? data.current_version : null,
    previous_version: typeof data.previous_version === "string" && VERSION.test(data.previous_version) ? data.previous_version : null,
    updated_at: typeof data.updated_at === "string" ? data.updated_at : null,
    last_used_at: typeof data.last_used_at === "string" ? data.last_used_at : null,
    use_count: typeof data.use_count === "number" && Number.isSafeInteger(data.use_count) && data.use_count >= 0 ? data.use_count : 0,
    source: typeof data.source === "string" ? data.source : "l2",
  };
}

function withSkillLock<T>(root: string, name: string, run: (skill: string) => T): T {
  const skill = skillPath(root, name);
  requireDir(root);
  const locks = join(root, ".locks");
  makeDir(locks);
  const lock = join(locks, name);
  try {
    mkdirSync(lock, { mode: 0o700 });
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "EEXIST") throw error;
    throw new DynamicSkillError(409, "Dynamic skill is busy");
  }
  try {
    return run(skill);
  } finally {
    rmdirSync(lock);
  }
}

function atomicJson(path: string, data: object, beforeRename?: () => void): void {
  const temp = join(dirname(path), ".metadata-" + randomUUID());
  const fd = openSync(temp, "wx", 0o600);
  try {
    try {
      writeFileSync(fd, JSON.stringify(data, null, 2) + "\n");
    } finally {
      closeSync(fd);
    }
    beforeRename?.();
    renameSync(temp, path);
  } finally {
    if (info(temp)) unlinkSync(temp);
  }
}

function pointTo(skill: string, version: string): void {
  const temp = join(skill, ".current-" + randomUUID());
  symlinkSync("versions/" + version, temp);
  try {
    renameSync(temp, join(skill, "current"));
  } finally {
    if (info(temp)) unlinkSync(temp);
  }
}

function activate(skill: string, version: string, previous?: string, staged?: string): DynamicSkillMeta {
  const meta = { ...readMeta(skill), current_version: version, previous_version: previous ?? null,
    updated_at: new Date().toISOString() };
  const path = join(skill, "meta.json");
  if (info(path)?.isDirectory()) throw new DynamicSkillError(409, "Invalid dynamic skill metadata path");
  const target = join(skill, "versions", version);
  let installed = false;
  let switched = false;
  try {
    atomicJson(path, meta, () => {
      if (staged) {
        renameSync(staged, target);
        installed = true;
      }
      pointTo(skill, version);
      switched = true;
    });
  } catch (error) {
    if (switched) {
      if (previous) pointTo(skill, previous);
      else unlinkSync(join(skill, "current"));
    }
    if (installed && staged) renameSync(target, staged);
    throw error;
  }
  return meta;
}

export function listDynamicSkillIndex(root: string): DynamicSkillIndex[] {
  root = assertDynamicSkillsRoot(root);
  if (!info(root)) return [];
  const index: DynamicSkillIndex[] = [];
  for (const entry of readdirSync(root, { withFileTypes: true })) {
    if (!entry.isDirectory() || !validateSkillName(entry.name)) continue;
    try {
      const name = entry.name;
      const skill = skillPath(root, name);
      const version = currentVersion(skill);
      if (!version) continue;
      const dir = versionPath(skill, version);
      const { description } = validateSkillMarkdown(readHeader(join(dir, "SKILL.md")), name);
      const { last_used_at, use_count } = readMeta(skill);
      index.push({ name, description, version, last_used_at, use_count, skill_dir: dir });
    } catch (error) {
      if (!(error instanceof DynamicSkillError) && !missing(error)) throw error;
    }
  }
  return index.sort((a, b) => a.name.localeCompare(b.name));
}

function skillFiles(dir: string, prefix = ""): string[] {
  const files: string[] = [];
  requireDir(join(dir, prefix));
  for (const entry of readdirSync(join(dir, prefix), { withFileTypes: true })) {
    const local = join(prefix, entry.name);
    if (entry.isDirectory()) files.push(...skillFiles(dir, local));
    else if (entry.isFile() && info(join(dir, local))?.nlink === 1) files.push(local);
    else throw new DynamicSkillError(409, "Dynamic skill contains a link or special file");
  }
  return files.sort();
}

export function loadDynamicSkill(root: string, name: string, snapshotDir?: string) {
  return withSkillLock(assertDynamicSkillsRoot(root), name, skill => {
    const version = currentVersion(skill);
    if (!version) throw new DynamicSkillError(404, "Dynamic skill has no current version");
    const dir = versionPath(skill, version);
    const filePath = join(dir, "SKILL.md");
    const content = regularFile(filePath, fd => readFileSync(fd, "utf8"));
    const fields = validateSkillMarkdown(content, name);
    const files = skillFiles(dir);
    if (snapshotDir) {
      for (const local of files) {
        const path = join(snapshotDir, local);
        mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
        const data = local === "SKILL.md" ? content : regularFile(join(dir, local), fd => readFileSync(fd));
        writeFileSync(path, data, { mode: 0o400, flag: "wx" });
      }
    }
    const meta = readMeta(skill);
    const last_used_at = new Date().toISOString();
    const use_count = Math.min(meta.use_count + 1, Number.MAX_SAFE_INTEGER);
    const previous_version = meta.current_version && meta.current_version !== version ?
      meta.current_version : meta.previous_version;
    atomicJson(join(skill, "meta.json"), { ...meta, current_version: version, previous_version,
      updated_at: meta.updated_at ?? last_used_at, last_used_at, use_count });
    return { ...fields, version, last_used_at, use_count, skill_dir: snapshotDir ?? dir, content, files };
  });
}

function validateFiles(files: Record<string, string>, name: string): void {
  if (!files || typeof files !== "object" || Array.isArray(files) ||
      !Object.hasOwn(files, "SKILL.md") || typeof files["SKILL.md"] !== "string") {
    throw new DynamicSkillError(400, "Dynamic skill files must include SKILL.md");
  }
  for (const [path, content] of Object.entries(files)) {
    if (typeof content !== "string" || /[\\:\x00-\x1f\x7f]/.test(path) ||
        path.split("/").some(part => !part || part === "." || part === "..")) {
      throw new DynamicSkillError(400, "Invalid dynamic skill file path or content");
    }
    for (let parent = dirname(path); parent !== "."; parent = dirname(parent)) {
      if (Object.hasOwn(files, parent)) throw new DynamicSkillError(400, "Conflicting dynamic skill file paths");
    }
  }
  validateSkillMarkdown(files["SKILL.md"], name);
}

export function ensureDynamicSkillsRoot(root: string, publicRoot?: string): string {
  const path = assertDynamicSkillsRoot(root, publicRoot);
  mkdirSync(path, { recursive: true, mode: 0o700 });
  return path;
}

// A draft is an unpublished request body for the existing authenticated publish route.
export function draftDynamicSkill(root: string, name: string, description: string, procedure: string, acceptance: string) {
  if (!validateSkillName(name) || ![description, procedure, acceptance].every(value => typeof value === "string" && value.trim())) {
    throw new DynamicSkillError(400, "A skill draft requires a valid name, description, procedure and acceptance criteria");
  }
  const markdown = [
    "---", "name: " + JSON.stringify(name), "description: " + JSON.stringify(description.trim().replace(/\s+/g, " ")),
    "---", "", "## 做法", procedure.trim(), "", "## 验收要点", acceptance.trim(), "",
  ].join("\n");
  const files = { "SKILL.md": markdown };
  validateFiles(files, name);
  const version = randomUUID();
  const dir = join(ensureDynamicSkillsRoot(root), ".drafts");
  makeDir(dir);
  const draft = name + "-" + version + ".json";
  atomicJson(join(dir, draft), { version, files });
  return { name, draft, version, published: false };
}

export function publishDynamicSkillVersion(root: string, name: string, version: string, files: Record<string, string>) {
  if (!validateSkillName(name)) throw new DynamicSkillError(400, "Invalid dynamic skill name");
  if (typeof version !== "string" || !VERSION.test(version)) throw new DynamicSkillError(400, "Invalid dynamic skill version");
  validateFiles(files, name);
  root = ensureDynamicSkillsRoot(root);
  return withSkillLock(root, name, skill => {
    makeDir(skill);
    const previous = currentVersion(skill);
    const versions = join(skill, "versions");
    makeDir(versions);
    const dest = join(versions, version);
    if (info(dest)) throw new DynamicSkillError(409, "Dynamic skill version already exists");
    const staging = mkdtempSync(join(versions, ".staging-"));
    try {
      for (const [local, content] of Object.entries(files)) {
        const path = join(staging, local);
        mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
        writeFileSync(path, content, { mode: 0o600, flag: "wx" });
      }
      return activate(skill, version, previous, staging);
    } finally {
      if (info(staging)) rmSync(staging, { recursive: true });
    }
  });
}

export function rollbackDynamicSkill(root: string, name: string) {
  return withSkillLock(assertDynamicSkillsRoot(root), name, skill => {
    const current = currentVersion(skill);
    const meta = readMeta(skill);
    const previous = meta.current_version && meta.current_version !== current ? meta.current_version : meta.previous_version;
    if (!current || !previous || previous === current) throw new DynamicSkillError(409, "No previous dynamic skill version");
    const dir = versionPath(skill, previous);
    validateSkillMarkdown(readHeader(join(dir, "SKILL.md")), name);
    skillFiles(dir);
    return activate(skill, previous, current);
  });
}

export function archiveDynamicSkill(root: string, name: string, reason: string) {
  if (typeof reason !== "string" || !reason.trim()) throw new DynamicSkillError(400, "Archive reason is required");
  root = assertDynamicSkillsRoot(root);
  return withSkillLock(root, name, skill => {
    requireDir(skill);
    const archives = join(root, "_archived");
    makeDir(archives);
    const archived_at = new Date().toISOString();
    const archive_name = archived_at.replace(/[:.]/g, "-") + "-" + randomUUID().slice(0, 8) + "-" + name;
    const destination = join(archives, archive_name);
    if (info(destination)) throw new DynamicSkillError(409, "Dynamic skill archive already exists");
    const record = { name, archive_name, reason: reason.trim(), archived_at };
    atomicJson(join(skill, ARCHIVE_MANIFEST), record);
    renameSync(skill, destination);
    return record;
  });
}

export function restoreDynamicSkill(root: string, archiveName: string) {
  const name = ARCHIVE.exec(archiveName)?.[1];
  if (!name) throw new DynamicSkillError(400, "Invalid dynamic skill archive name");
  root = assertDynamicSkillsRoot(root);
  return withSkillLock(root, name, skill => {
    const archives = join(root, "_archived");
    requireDir(archives);
    const source = join(archives, archiveName);
    requireDir(source);
    const record = jsonFile(join(source, ARCHIVE_MANIFEST));
    if (record.name !== name || record.archive_name !== archiveName) {
      throw new DynamicSkillError(409, "Invalid dynamic skill archive manifest");
    }
    if (info(skill)) throw new DynamicSkillError(409, "Dynamic skill already exists");
    renameSync(source, skill);
    return { name, archive_name: archiveName };
  });
}
