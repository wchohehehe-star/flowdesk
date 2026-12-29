"use strict";

const fs = require("fs");
const vm = require("vm");

function makeElement(id) {
  const node = {
    id,
    hidden: false,
    disabled: false,
    textContent: "",
    className: "",
    dataset: {},
    children: [],
    classList: { toggle() {}, add() {}, remove() {} },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = nodes; },
    remove() {},
    addEventListener() {},
    setAttribute() {},
    querySelector() { return makeElement(""); },
  };
  return node;
}

function createEnv(options) {
  const store = { ...(options.storage || {}) };
  const elements = new Map();
  const timers = [];
  const fetches = [];
  let fetchImpl = options.fetchImpl;
  const document = {
    querySelector(selector) {
      if (!elements.has(selector)) elements.set(selector, makeElement(selector));
      return elements.get(selector);
    },
    querySelectorAll(selector) {
      if (selector === ".tab") return [makeElement("home"), makeElement("tw")];
      return [];
    },
    createElement(tag) { return makeElement(tag); },
    createElementNS(_ns, tag) { return makeElement(tag); },
    body: makeElement("body"),
  };
  const context = {
    console,
    document,
    localStorage: {
      getItem(key) { return Object.prototype.hasOwnProperty.call(store, key) ? store[key] : null; },
      setItem(key, value) { store[key] = String(value); },
    },
    fetch(url) {
      fetches.push(url);
      return fetchImpl(url, fetches.length);
    },
    setTimeout(fn, delay) {
      const timer = { fn, delay, cleared: false };
      timers.push(timer);
      return timer;
    },
    clearTimeout(timer) { if (timer) timer.cleared = true; },
    Date,
    Math,
    JSON,
    Number,
    String,
    Boolean,
    Array,
    Object,
    Promise,
  };
  context.window = context;
  context.globalThis = context;
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(options.appPath, "utf8"), context);
  for (const script of options.scripts || []) {
    vm.runInContext(fs.readFileSync(script, "utf8"), context);
  }
  vm.runInContext("globalThis.__state = state;", context);
  return {
    context,
    fetches,
    timers,
    status() { return document.querySelector("#status").textContent; },
    refreshDisabled() { return Boolean(document.querySelector("#refresh").disabled); },
    liveHidden() { return Boolean(document.querySelector("#live").hidden); },
    pendingTimers() { return timers.filter((timer) => !timer.cleared); },
    async flush() {
      await Promise.resolve();
      await Promise.resolve();
      await new Promise((resolve) => setImmediate(resolve));
    },
    async runTimers() {
      const due = timers.filter((timer) => !timer.cleared);
      for (const timer of due) {
        timer.cleared = true;
        timer.fn();
      }
      await this.flush();
    },
    setFetch(fn) { fetchImpl = fn; },
  };
}

module.exports = { createEnv };
