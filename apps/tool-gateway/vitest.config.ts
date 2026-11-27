import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    projects: [
      { extends: true, test: { name: "unit", include: ["test/unit/**/*.spec.ts"] } },
      {
        extends: true,
        test: {
          name: "integration",
          include: ["test/integration/**/*.spec.ts"],
          // One file at a time: they share the database (each uses its own tenant).
          fileParallelism: false,
          testTimeout: 20_000,
        },
      },
    ],
  },
});
