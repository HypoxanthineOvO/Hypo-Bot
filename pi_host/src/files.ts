import {
  closeSync, constants, fstatSync, fsyncSync, mkdirSync, openSync, readFileSync, readSync,
  renameSync, statSync, truncateSync, writeFileSync,
} from "node:fs";
import { open } from "node:fs/promises";
import { setImmediate } from "node:timers/promises";
import { dirname } from "node:path";
import { randomUUID } from "node:crypto";

export function privateDirectory(path: string): void {
  mkdirSync(path, { recursive: true, mode: 0o700 });
  const info = statSync(path);
  if (!info.isDirectory() || info.uid !== process.getuid?.() || (info.mode & 0o077)) {
    throw new Error("Pi Host data directory must be private");
  }
}

export function readPrivate(path: string): string {
  const fd = openSync(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const info = fstatSync(fd);
    if (!info.isFile() || info.uid !== process.getuid?.() || (info.mode & 0o777) !== 0o600) {
      throw new Error("Pi Host credential must be a regular file owned by the current user with mode 600");
    }
    return readFileSync(fd, "utf8");
  } finally {
    closeSync(fd);
  }
}

function syncDirectory(path: string): void {
  const fd = openSync(path, "r");
  try {
    fsyncSync(fd);
  } finally {
    closeSync(fd);
  }
}

export function writePrivate(path: string, content: string): void {
  const pending = path + "." + randomUUID();
  const fd = openSync(pending, "wx", 0o600);
  try {
    writeFileSync(fd, content);
    fsyncSync(fd);
  } finally {
    closeSync(fd);
  }
  renameSync(pending, path);
  syncDirectory(dirname(path));
}

export interface JournalRange { start: number; end: number }

// Retirement is the last record, possibly followed by the active turn's cancellation.
// A miss (e.g. an unusually long legacy tail) falls back to normal replay.
export function hasRetiredRecord(path: string): boolean {
  let fd: number;
  try {
    fd = openSync(path, "r");
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return false;
    throw error;
  }
  try {
    const size = fstatSync(fd).size;
    const tail = Buffer.alloc(Math.min(size, 4096));
    readSync(fd, tail, 0, tail.length, size - tail.length);
    return /(?:^|\n)\{"type":"retired"\}\n/.test(tail.toString());
  } finally {
    closeSync(fd);
  }
}

export class Journal<T> {
  private path: string;
  private offset = 0;
  private newFile = false;
  private batch: string[] = [];
  private tail = Promise.resolve();
  failed = false;

  constructor(path: string) {
    this.path = path;
  }

  *recover(): Generator<[T, JournalRange]> {
    let content: Buffer;
    try {
      content = readFileSync(this.path);
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
      this.newFile = true;
      return;
    }
    // Ignore only a torn final line. Use byte offsets even for multibyte UTF-8.
    const end = content.lastIndexOf(10) + 1;
    if (end !== content.length) truncateSync(this.path, end);
    while (this.offset < end) {
      const start = this.offset;
      this.offset = content.indexOf(10, start) + 1;
      yield [JSON.parse(content.toString("utf8", start, this.offset)), { start, end: this.offset }];
    }
  }

  append(record: T): JournalRange {
    if (this.failed) throw new Error("Pi Host journal needs recovery");
    const line = JSON.stringify(record) + "\n";
    const start = this.offset;
    this.offset += Buffer.byteLength(line);
    if (!this.batch.length) {
      // One writer per journal. Gather same-turn records and anything queued behind a slow sync.
      this.tail = this.tail.then(async () => {
        await setImmediate();
        const content = this.batch.join("");
        this.batch = [];
        const file = await open(this.path, "a", 0o600);
        try {
          await file.writeFile(content);
          await file.sync();
        } finally {
          await file.close();
        }
        if (this.newFile) {
          const dir = await open(dirname(this.path), "r");
          try {
            await dir.sync();
          } finally {
            await dir.close();
          }
          this.newFile = false;
        }
      });
      // Never append after a possibly partial write. Keep the rejection for all flush callers.
      void this.tail.catch(() => {
        this.failed = true;
        this.batch = [];
      });
    }
    this.batch.push(line);
    return { start, end: this.offset };
  }

  flush(): Promise<void> {
    return this.tail;
  }

  async read(ranges: JournalRange[]): Promise<T[]> {
    if (!ranges.length) return [];
    const file = await open(this.path, "r");
    try {
      const result: T[] = [];
      for (let i = 0; i < ranges.length;) {
        const start = ranges[i].start;
        let end = ranges[i++].end;
        while (ranges[i]?.start === end) end = ranges[i++].end;
        const buffer = Buffer.allocUnsafe(end - start);
        for (let pos = 0; pos < buffer.length;) {
          const { bytesRead } = await file.read(buffer, pos, buffer.length - pos, start + pos);
          if (!bytesRead) throw new Error("Pi Host journal truncated");
          pos += bytesRead;
        }
        for (const line of buffer.toString("utf8", 0, buffer.length - 1).split("\n")) {
          result.push(JSON.parse(line));
        }
      }
      return result;
    } finally {
      await file.close();
    }
  }
}
