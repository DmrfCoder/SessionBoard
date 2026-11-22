// Board-owned paths (/api/, /assets/, /tasks/, /?...) are prefixed with the base path.

const boardPath=path=>typeof path==='string'&&(/^\/(?:api\/|assets\/|tasks\/|\?|$)/).test(path)?boardBase+path:path;
