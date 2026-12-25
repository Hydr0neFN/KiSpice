// Access to the server.

/** An answer of the server with an error. message is a text for the user, parts holds the references that the simulator names. */
export class ApiError extends Error {
  constructor(status, message, parts = [], more = {}) {
    super(message);
    this.status = status;
    this.parts = parts;
    this.rerun = Boolean(more.rerun); // the run does not hold this current: run again
    this.log = more.log || [];
  }
}

/** Ask the server. Returns the JSON data, or the text when the answer is not JSON. Throws ApiError. */
export async function api(method, path, body) {
  let answer;
  try {
    answer = await fetch(path, {
      method,
      headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError(0, 'KiSpice does not answer. Start it again from KiCad or from the terminal.');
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
