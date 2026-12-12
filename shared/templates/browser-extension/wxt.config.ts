import { defineConfig } from "wxt";

export default defineConfig({
  modules: ["@wxt-dev/module-react"],
  manifest: {
    name: "SoftwareFactory Extension Starter",
    description: "Cross-browser MV3 extension starter",
    permissions: ["storage"],
  },
});
