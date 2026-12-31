import { FlatCompat } from "@eslint/eslintrc";
import { dirname } from "path";
import { fileURLToPath } from "url";

const compat = new FlatCompat({ baseDirectory: dirname(fileURLToPath(import.meta.url)) });

const config = [
  {
    // Generated or vendored: the build copies Monaco into public/, Playwright writes its reports.
    ignores: [".next/**", "node_modules/**", "public/monaco/**", "next-env.d.ts", "test-results/**", "playwright-report/**"],
  },
  ...compat.extends("next/core-web-vitals", "next/typescript"),
  {
    // A spec that names a port itself reaches whatever a developer runs there, and cleans up in it.
    files: ["e2e/**/*.ts"],
    ignores: ["e2e/support/env.ts"],
    rules: {
      "no-restricted-syntax": [
        "error",
        ...["Literal[value=", "TemplateElement[value.raw="].map((node) => ({
          selector: `${node}/^(https?|wss?):\\u002F\\u002F(localhost|127\\.0\\.0\\.1):\\d/]`,
          message: "Take the address from e2e/support/env.ts: the suite's ports can be changed.",
        })),
      ],
    },
  },
];

export default config;
