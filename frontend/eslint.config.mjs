import js from "@eslint/js";
import jsxA11y from "eslint-plugin-jsx-a11y";
import tseslint from "typescript-eslint";
import reactHooks from "eslint-plugin-react-hooks";
import reactRefresh from "eslint-plugin-react-refresh";
import simpleImportSort from "eslint-plugin-simple-import-sort";
import testingLibrary from "eslint-plugin-testing-library";
import globals from "globals";
import { noRequestShortcut } from "./e2e/lint/no-request-shortcut.mts";
import { noRootRelativeUrl } from "./e2e/lint/no-root-relative-url.mts";

export default tseslint.config(
  {
    ignores: [
      "dist",
      "build",
      "coverage",
      "node_modules",
      "dev-dist",
      ".husky",
      "eslint.config.mjs",
      "vite.config.ts",
    ],
  },
  js.configs.recommended,
  ...tseslint.configs.recommended,
  {
    files: ["src/**/*.{ts,tsx}"],
    ...jsxA11y.flatConfigs.recommended,
    rules: {
      ...jsxA11y.flatConfigs.recommended.rules,
      // Warn-first for patterns where static JSX analysis misses dynamic role/content
      // (Mantine renderRoot, @dnd-kit spreads, ARIA 1.3 aria-description, scrollable
      // regions, and rich subtitle editor canvas/grid controls).
      "jsx-a11y/anchor-has-content": "warn",
      "jsx-a11y/click-events-have-key-events": "warn",
      "jsx-a11y/interactive-supports-focus": "warn",
      "jsx-a11y/media-has-caption": "warn",
      "jsx-a11y/no-autofocus": "warn",
      "jsx-a11y/no-noninteractive-element-interactions": "warn",
      "jsx-a11y/no-noninteractive-tabindex": "warn",
      "jsx-a11y/no-static-element-interactions": "warn",
      "jsx-a11y/role-supports-aria-props": "warn",
    },
  },
  {
    plugins: {
      "react-hooks": reactHooks,
      "react-refresh": reactRefresh.default || reactRefresh,
      "simple-import-sort": simpleImportSort,
    },
    languageOptions: {
      globals: {
        ...globals.browser,
        ...globals.node,
      },
    },
    rules: {
      ...reactHooks.configs.recommended.rules,
      "no-console": "error",
      camelcase: "warn",
      "no-restricted-imports": [
        "error",
        {
          patterns: ["..*"],
        },
      ],
      "simple-import-sort/imports": "error",
      "@typescript-eslint/explicit-module-boundary-types": "off",
      "@typescript-eslint/no-empty-function": "warn",
      "@typescript-eslint/no-empty-interface": "off",
      "@typescript-eslint/no-unused-vars": "warn",
      "@typescript-eslint/no-empty-object-type": "off",
      "@typescript-eslint/no-unused-expressions": "off",
      "no-useless-assignment": "off",
      "react-hooks/set-state-in-effect": "off",
      "react-hooks/refs": "off",
      "react-hooks/static-components": "off",
      "react-hooks/incompatible-library": "off",
    },
  },
  {
    files: ["**/*.ts", "**/*.tsx"],
    rules: {
      "simple-import-sort/imports": [
        "error",
        {
          groups: [
            [
              "^react",
              "^@mantine/",
              "^(\\w|@\\w)",
              "^\\u0000",
              "^@/\\w",
              "^\\.\\.(?!/?$)",
              "^\\.\\./?$",
              "^\\./(?=.*/)(?!/?$)",
              "^\\.(?!/?$)",
              "^\\./?$",
              "^.+\\.?(css)$",
            ],
          ],
        },
      ],
    },
  },
  {
    files: ["**/__tests__/**/*.[jt]s?(x)", "**/?(*.)+(spec|test).[jt]s?(x)"],
    ignores: ["e2e/**"],
    ...testingLibrary.configs["flat/react"],
  },
  {
    // Playwright, not React: fixtures take an empty object when they need no
    // other fixture, and their `use` callback is not a React hook.
    files: ["e2e/**/*.ts", "playwright.config.ts"],
    rules: {
      "no-empty-pattern": "off",
      "react-hooks/rules-of-hooks": "off",
    },
  },
  {
    // The e2e suite must resolve every URL against the path the instance
    // is served under, and never through a request context the guard
    // cannot see. The rules' own files say what they flag and why; the
    // harness's vitest checks (e2e/lib/*.test.ts) stand in for pages and
    // requests with plain strings, so the rules leave them alone.
    files: ["e2e/**/*.ts"],
    ignores: ["e2e/lib/**/*.test.ts"],
    plugins: {
      "bazarr-e2e": {
        rules: {
          "no-root-relative-url": noRootRelativeUrl,
          "no-request-shortcut": noRequestShortcut,
        },
      },
    },
    rules: {
      "bazarr-e2e/no-root-relative-url": "error",
      "bazarr-e2e/no-request-shortcut": "error",
    },
  },
);
