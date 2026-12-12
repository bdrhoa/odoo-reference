module.exports = {
    ...require("../playwright.config"),
    testDir: __dirname,
    testMatch: "kount.spec.js",
};
