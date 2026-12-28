// Access to the server.

/** The message when the server does not answer. */
export const NO_ANSWER = 'KiSpice does not answer. Start it again from KiCad or from the terminal.';

export const INSTANCE = globalThis.document?.querySelector('meta[name="kispice-instance"]')?.content;

const ERROR_CODE = /\bE-[0-9a-f]{6}\b/;

/** An answer of the server with an error. message is a text for the user, parts holds the references that the simulator names. */
export class ApiError extends Error {
  constructor(status, message, parts = [], more = {}) {
    super(message);
    this.status = status;
    this.parts = parts;
    this.rerun = Boolean(more.rerun); // the run does not hold this current: run again
    this.log = more.log || [];
    const found = ERROR_CODE.exec(message || '');
    this.code = more.code || (found ? found[0] : '');
  }
}

/** Ask the server. Returns the JSON data, or the text when the answer is not JSON. Throws ApiError. */
export async function api(method, path, body) {
  const headers = body === undefined ? {} : { 'Content-Type': 'application/json' };
  if (method !== 'GET' && INSTANCE) headers['X-KiSpice-Instance'] = INSTANCE;
  let answer;
  try {
    answer = await fetch(path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError(0, NO_ANSWER);
  }
  const json = (answer.headers.get('Content-Type') || '').includes('json');
  const data = json ? await answer.json() : await answer.text();
  if (!answer.ok) throw new ApiError(answer.status, (json && data.error) || answer.statusText, (json && data.parts) || [], json ? data : {});
  return data;
}

/** Make a function that does one call at a time. A call that comes during the work gives one more round, not a queue. */
export function single(work) {
  let busy = null;
  let again = false;
  return () => {
    if (busy) {
      again = true;
      return busy;
    }
    busy = (async () => {
      try {
        do {
          again = false;
          await work();
        } while (again);
      } finally {
        busy = null;
      }
    })();
    return busy;
  };
}
