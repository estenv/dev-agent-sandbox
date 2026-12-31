import { strictEqual } from "node:assert";
import { test } from "node:test";
import { marker } from "./dist/marker.js";

test("formats a smoke marker", () => {
  strictEqual(marker("typescript"), "typescript-smoke");
  strictEqual(marker("other"), "other-smoke");
});
