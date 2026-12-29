import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

function extractBlock(source: string, headerPattern: RegExp): string | null {
  const match = headerPattern.exec(source);
  if (!match) return null;
  const openBrace = source.indexOf("{", match.index);
  if (openBrace === -1) return null;
  let depth = 0;
  for (let i = openBrace; i < source.length; i += 1) {
    if (source[i] === "{") depth += 1;
    else if (source[i] === "}") {
      depth -= 1;
      if (depth === 0) return source.slice(match.index, i + 1);
    }
  }
  return null;
}

describe("web/nginx.conf", () => {
  const nginxConf = readFileSync(resolve(import.meta.dirname, "../nginx.conf"), "utf8");

  it("uses location ^~ /assets/ with immutable caching so static-extension regexes do not shadow Vite bundles", () => {
    expect(nginxConf).not.toMatch(/^\s*location\s+\/assets\/\s*\{/m);

    const assetsBlock = extractBlock(nginxConf, /^\s*location\s+\^~\s+\/assets\/\s*\{/m);
    expect(assetsBlock).not.toBeNull();
    expect(assetsBlock).toMatch(/try_files\s+\$uri\s+=404;/);
    expect(assetsBlock).toMatch(
      /add_header\s+Cache-Control\s+"public,\s*max-age=31536000,\s*immutable";/
    );
    expect(assetsBlock).toMatch(/location\s+~\s+\/\\\.\s*\{\s*return\s+404;\s*\}/);
  });
});
