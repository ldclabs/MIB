// Minimal ambient Node.js declarations so `tsc -p tsconfig.json` succeeds
// offline without `npm install` when `node_modules/@types/node` is absent.

interface Buffer extends Uint8Array {
  toString(encoding?: string): string;
}

declare const Buffer: {
  from(input: string | Uint8Array, encoding?: string): Buffer;
  isBuffer(obj: unknown): obj is Buffer;
  concat(list: readonly Uint8Array[], totalLength?: number): Buffer;
  byteLength(string: string, encoding?: string): number;
};

declare const process: {
  stdin: NodeJS.ReadableStream;
  stdout: { write(chunk: string | Uint8Array): boolean };
  stderr: { write(chunk: string | Uint8Array): boolean };
  env: Record<string, string | undefined>;
};

declare namespace NodeJS {
  interface ReadableStream {
    [Symbol.asyncIterator](): AsyncIterableIterator<Buffer | string>;
  }
}

declare module "node:http" {
  export interface IncomingMessage {
    url?: string;
    method?: string;
    headers: Record<string, string | string[] | undefined>;
    [Symbol.asyncIterator](): AsyncIterableIterator<Buffer | Uint8Array | string>;
  }

  export interface ServerResponse {
    writeHead(statusCode: number, headers?: Record<string, string>): this;
    end(chunk?: string | Uint8Array): this;
  }

  export interface AddressInfo {
    address: string;
    family: string;
    port: number;
  }

  export interface Server {
    listen(port?: number, hostname?: string, listeningListener?: () => void): this;
    address(): AddressInfo | string | null;
    close(callback?: (err?: Error) => void): this;
    once(event: string, listener: (...args: unknown[]) => void): this;
  }

  export function createServer(
    requestListener?: (req: IncomingMessage, res: ServerResponse) => void | Promise<void>
  ): Server;

  const http: {
    createServer: typeof createServer;
  };
  export default http;
}

declare module "node:readline" {
  export interface Interface {
    on(event: "line", listener: (input: string) => void | Promise<void>): this;
    on(event: "close", listener: () => void): this;
    close(): void;
  }

  export function createInterface(options: {
    input: NodeJS.ReadableStream;
    crlfDelay?: number;
  }): Interface;

  const readline: {
    createInterface: typeof createInterface;
  };
  export default readline;
}
