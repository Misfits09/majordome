/** The editor's language of a file, by its extension. */
const LANGUAGES: Record<string, string> = {
  css: "css",
  go: "go",
  html: "html",
  java: "java",
  js: "javascript",
  json: "json",
  jsx: "javascript",
  md: "markdown",
  py: "python",
  rs: "rust",
  sh: "shell",
  sql: "sql",
  toml: "ini",
  ts: "typescript",
  tsx: "typescript",
  yaml: "yaml",
  yml: "yaml",
};

export const languageOf = (path: string): string => LANGUAGES[path.split(".").pop()?.toLowerCase() ?? ""] ?? "plaintext";
