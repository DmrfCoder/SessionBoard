// Base path the page is served under: set by the remote gateway, empty when the board serves the page itself.

const boardBase=document.querySelector('meta[name="board-base-path"]')?.content||'';
