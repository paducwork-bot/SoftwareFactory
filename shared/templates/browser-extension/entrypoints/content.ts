export default defineContentScript({
  matches: ["*://*.example.com/*"],
  main() {
    console.log("Content script ready");
  },
});
