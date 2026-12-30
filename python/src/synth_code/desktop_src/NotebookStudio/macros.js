"use strict";

// Macros that a text defines for its own formulas: read as literal definitions, expanded as text. A formula whose
// macro has two meanings, lacks an argument or grows without end is refused whole, so its LaTeX stays. The terminal
// follows the same rules (math_macros.py); tests/fixtures/math_macros.json holds both to them.
const NotebookMacros = (() => {
  // As in limits.toml: macros_max, macro_body_chars_max, macro_expansions_max, macro_expanded_chars_max.
  const LIMITS = {macros: 256, body: 1024, expansions: 300, expanded: 8192};
  const FAULT = {twoMeanings: "two meanings", unusable: "unsupported definition", noArgument: "missing argument",
    tooLong: "too many expansions"};
  // Whose definition it is. What the person and the manuscript define holds for every agent.
  const OWNER = {shared: "shared", agent: "agent"};
  const named = names => new Set(names.trim().split(/\s+/).map(name => "\\" + name));
  const HEADS = named("newcommand renewcommand providecommand DeclareRobustCommand DeclareMathOperator def");
  // These change meanings in ways that a literal definition does not say.
  const FORBIDDEN = named("let futurelet gdef edef xdef global long newenvironment");
  // KaTeX's own shorthands: LaTeX leaves these names free, so a text may define them.
  const SHORTHANDS = named(`
    darr dArr Darr lang rang uarr uArr Uarr N R Z alef alefsym Alpha Beta bull Chi clubs cnums Complex Dagger
    diamonds empty Epsilon Eta exist harr hArr Harr hearts image infin Iota isin Kappa larr lArr Larr lrarr
    lrArr Lrarr Mu natnums Nu Omicron plusmn rarr rArr Rarr real reals Reals Rho sdot sect spades sub sube supe
    Tau thetasym weierp Zeta bra ket braket Bra Ket Braket Set set argmin argmax plim arcctg arctg ch cosec cotg
    ctg cth sh tg th blue teal green gold red maroon purple mint gray pink orange kaBlue kaGreen KaTeX bold sout
    message errmessage show origof imageof`);
  const COLOUR = /^\\(?:blue|teal|green|gold|red|maroon|purple|mint|gray)[A-I]$/;
  // Commands of LaTeX that KaTeX does not know.
  const UNKNOWN = named(`
    DeclareMathOperator DeclareRobustCommand bottomrule cr eqref label mbox midrule newenvironment qed ref strut
    toprule`);
  // How many arguments a command takes: a macro in the place of one is one argument, whatever it holds.
  const ARGUMENTS = new Map([[1, `text textrm textbf textit texttt textsf textnormal textup textmd mbox hbox mathrm mathit
    mathnormal mathbb mathcal mathscr mathfrak mathbf boldsymbol bm pmb mathsf mathtt hat widehat bar overline tilde
    widetilde vec overrightarrow overleftarrow overleftrightarrow dot ddot dddot ddddot check widecheck breve acute grave
    mathring underline sqrt xrightarrow xleftarrow xRightarrow xLeftarrow underbrace overbrace boxed fbox tag pmod mod pod
    substack operatorname phantom hphantom vphantom mathop mathbin mathrel mathord mathopen mathclose mathpunct mathinner
    cancel bcancel xcancel smash llap rlap mathllap mathrlap mathclap`],
    [2, "frac dfrac tfrac cfrac binom dbinom tbinom overset stackrel underset textcolor"]]
    .flatMap(([count, names]) => [...named(names)].map(name => [name, count])));
  const OPTIONAL = named("sqrt xrightarrow xleftarrow xRightarrow xLeftarrow smash cfrac");
  const STARRED = named("operatorname tag");
  const DEFINES = /\\(?:(?:new|renew|provide)command|def|Declare)/;
  const CONTROL = /\\(?:[A-Za-z@]+|[^])/g, TOKEN = /\\(?:[A-Za-z@]+|[^])|\s+|[^]/g;
  const NAME = /\*?\s*(?:\{\s*(\\(?:[A-Za-z@]+|[^A-Za-z@\s]))\s*\}|(\\(?:[A-Za-z@]+|[^A-Za-z@\s])))\s*/y;
  const ARITY = /\[([0-9])\]\s*/y, PARAMETERS = /(?:#[1-9]\s*)*/y, BRACKETS = /\\[^]|[{}\]]/g, GAP = /\s*/y;
  const LINE_START = / {0,3}(?=\\)/y, LINE_END = /[ \t]*(?:\n|$)/y, BLANKS = /[ \t]*/y, EMPTY_LINE = /\n[ \t]*\n/;
  const at = (pattern, source, offset) => { pattern.lastIndex = offset; return pattern.exec(source); };
  const tokens = text => text.match(TOKEN) || [];
  const controls = text => text.match(CONTROL) || [];
  const blank = token => /^\s/.test(token);
  const defining = token => HEADS.has(token) || FORBIDDEN.has(token);
  class Refused extends Error {
    constructor(fault, name = "") { super(fault); this.fault = fault; this.name = name; }
  }

  // Where the group that opens at OFFSET closes, or -1 within the longest body.
  function closed(source, offset, closing) {
    const stop = offset + LIMITS.body + 2;
    let depth = 0;
    BRACKETS.lastIndex = offset + 1;
    for (let match; (match = BRACKETS.exec(source)) && match.index < stop;) {
      if (match[0] === closing && !depth) return match.index;
      depth += (match[0] === "{") - (match[0] === "}");
      if (depth < 0) return -1;
    }
    return -1;
  }
  // A body that says its meaning by itself: its own arguments, no comment and no further definition.
  function usable(body, arity) {
    const all = tokens(body);
    return !all.some((token, i) => token === "%" || defining(token) ||
      (token === "#" && !(/^[1-9]$/.test(all[i + 1] || "") && +all[i + 1] <= arity)));
  }
  // The definition whose command stands at START; null when it names nothing. MACRO is null when its meaning cannot be used.
  function definition(source, start) {
    const head = at(CONTROL, source, start);
    if (head?.index !== start || !HEADS.has(head[0])) return null;
    const after = start + head[0].length, name = at(NAME, source, after);
    if (!name) return null;
    let offset = after + name[0].length, arity = 0, fallback = null;
    const found = {name: name[1] || name[2], macro: null, start, end: offset, provides: false};
    if (head[0] === "\\def") {
      const parameters = at(PARAMETERS, source, offset)[0], numbers = parameters.match(/[1-9]/g) || [];
      if (numbers.some((number, i) => +number !== i + 1)) return found;
      arity = numbers.length;
      offset += parameters.length;
    } else if (head[0] !== "\\DeclareMathOperator") {
      const count = at(ARITY, source, offset);
      if (count) { arity = +count[1]; offset += count[0].length; }
      if (arity && source[offset] === "[") {
        const closing = closed(source, offset, "]");
        if (closing < 0) return found;
        fallback = source.slice(offset + 1, closing);
        offset = closing + 1;
        offset += at(GAP, source, offset)[0].length;
      }
    }
    const closing = source[offset] === "{" ? closed(source, offset, "}") : -1;
    if (closing < 0) return found;
    const body = source.slice(offset + 1, closing), operator = head[0] === "\\DeclareMathOperator";
    found.end = closing + 1;
    if (!usable(body, arity) || (fallback !== null && !usable(fallback, 0))) return found;
    found.macro = {arity, fallback, body: operator ? "\\operatorname" + (source[after] === "*" ? "*" : "") + "{" + body + "}" : body};
    found.provides = head[0] === "\\providecommand";
    return found;
  }
  // Every definition of a formula or of a manuscript's file.
  function all(source) {
    const found = [];
    for (let offset = 0, match; (match = at(CONTROL, source, offset));) {
      const one = HEADS.has(match[0]) ? definition(source, match.index) : null;
      if (one) found.push(one);
      offset = one ? one.end : match.index + match[0].length;
    }
    return found;
  }
  // The definitions of a line at OFFSET that holds nothing else, and where it ends. A body may go on over lines.
  function line(text, offset) {
    const start = at(LINE_START, text, offset);
    if (!start) return null;
    const found = [];
    offset += start[0].length;
    for (let one; (one = definition(text, offset));) {
      if (EMPTY_LINE.test(text.slice(one.start, one.end))) return null;
      found.push(one);
      if (!one.macro && !at(LINE_END, text, one.end)) {
        // What it meant is unknown, so the rest of its line belongs to it.
        const stop = text.indexOf("\n", one.end);
        return {definitions: found, end: stop < 0 ? text.length : stop + 1};
      }
      offset = one.end + at(BLANKS, text, one.end)[0].length;
    }
    const end = at(LINE_END, text, offset);
    return found.length && end ? {definitions: found, end: offset + end[0].length} : null;
  }
  // Whether the end of TEXT from the line at OFFSET may yet become a definition.
  function opens(text, offset) {
    const start = at(LINE_START, text, offset);
    if (!start || text.length - offset > 2 * LIMITS.body || EMPTY_LINE.test(text.slice(offset))) return false;
    const rest = text.slice(offset + start[0].length);
    if ([...HEADS].some(head => head.startsWith(rest))) return true;
    const whole = line(text, offset);
    // A whole definition may be followed by another one on its line; an unusable one may still be arriving.
    if (whole) return (whole.end >= text.length && !text.endsWith("\n")) || !whole.definitions.at(-1).macro;
    return HEADS.has(at(CONTROL, rest, 0)?.[0]) && !rest.includes("\n");
  }

  const same = (a, b) => a === b || (!!a && !!b && a.arity === b.arity && a.fallback === b.fallback && a.body === b.body);
  const known = new Map();
  // Whether LaTeX has a command of this name. KaTeX says so, except for its own shorthands.
  function builtIn(name, api = typeof katex === "undefined" ? null : katex) {
    if (UNKNOWN.has(name)) return true;
    if (!api || name.includes("@") || SHORTHANDS.has(name) || COLOUR.test(name)) return false;
    if (!known.has(name)) {
      let message = "";
      try { api.__renderToDomTree(name + " ", {throwOnError: true, strict: "error", trust: false}); } catch (err) { message = String(err?.message); }
      known.set(name, !/Undefined control sequence/.test(message));
    }
    return known.get(name);
  }
  // The macros that hold at one place. An agent's definition never changes what a command, the person or the
  // manuscript already says.
  class Scope {
    constructor(shared = new Map(), own = new Map()) { this.shared = shared; this.own = own; }
    has(name) { return this.own.has(name) || this.shared.has(name); }
    meaning(name) {
      const own = this.own.get(name), shared = this.shared.get(name);
      if (this.own.has(name) && (this.shared.has(name) ? !same(own, shared) : builtIn(name))) throw new Refused(FAULT.twoMeanings, name);
      if (!(own || shared)) throw new Refused(FAULT.unusable, name);
      return own || shared;
    }
    with(definitions, owner = OWNER.agent) {
      let scope = this;
      for (const {name, macro, provides} of definitions) {
        const table = scope[owner === OWNER.shared ? "shared" : "own"];
        if ((provides && (scope.has(name) || builtIn(name))) || (!table.has(name) && table.size >= LIMITS.macros)) continue;
        const next = new Map(table).set(name, macro);
        scope = owner === OWNER.shared ? new Scope(next, scope.own) : new Scope(scope.shared, next);
      }
      return scope;
    }
    equals(other) { return JSON.stringify([...this.shared, ...this.own]) === JSON.stringify([...other.shared, ...other.own]); }
  }
  const NONE = new Scope();

  // The next group or single token off REST, whose end comes first.
  function argument(rest, closing = "}") {
    while (rest.length && blank(rest.at(-1))) rest.pop();
    if (!rest.length || rest.at(-1) === "}") throw new Refused(FAULT.noArgument);
    const first = rest.pop();
    if (closing === "}" && first !== "{") return [first];
    const taken = [];
    for (let depth = 0; rest.length;) {
      const token = rest.pop();
      if (token === closing && !depth) return taken;
      depth += (token === "{") - (token === "}");
      taken.push(token);
    }
    throw new Refused(FAULT.noArgument);
  }
  const ahead = rest => rest.findLast(token => !blank(token));
  // The body of MACRO with its arguments, which are taken off REST. ROOM is what the formula may still grow.
  function putIn({arity, fallback, body}, rest, room, name) {
    const given = [];
    if (fallback !== null) given.push(ahead(rest) === "[" ? argument(rest, "]") : tokens(fallback));
    while (given.length < arity) given.push(argument(rest));
    const out = [], parts = tokens(body);
    for (let i = 0; i < parts.length; i++) {
      const put = parts[i] === "#" ? given[parts[++i] - 1] : [parts[i]];
      for (const token of put) room -= token.length;
      if (room < 0) throw new Refused(FAULT.tooLong, name);
      for (const token of put) out.push(token);
    }
    return {body: out, room};
  }
  // How many of PARTS are one command with all of its arguments; 0 when they do not start so.
  function firstCommand(parts) {
    const start = parts.findIndex(token => !blank(token)), owed = ARGUMENTS.get(parts[start]);
    if (!owed) return 0;
    const rest = parts.slice(start + 1).reverse();
    try {
      if (OPTIONAL.has(parts[start]) && ahead(rest) === "[") argument(rest, "]");
      for (let i = 0; i < owed; i++) argument(rest);
    } catch (err) {
      if (err instanceof Refused) return 0;
      throw err;
    }
    return parts.length - rest.length;
  }
  function expanded(source, scope) {
    const rest = tokens(source).reverse(), out = [], groups = [{closing: "", owed: 0, option: false}];
    let steps = 0, room = LIMITS.expanded, script = false, last = "";
    while (rest.length) {
      const token = rest.pop(), group = groups.at(-1);
      if (FORBIDDEN.has(token)) throw new Refused(FAULT.unusable, token);
      if (scope.has(token)) {
        if (group.owed) { rest.push("}", token, "{"); continue; }
        const macro = scope.meaning(token);
        if (++steps > LIMITS.expansions) throw new Refused(FAULT.tooLong, token);
        if (/[A-Za-z]$/.test(token) && rest.length && blank(rest.at(-1))) rest.pop();
        let body;
        ({body, room} = putIn(macro, rest, room, token));
        const length = script ? firstCommand(body) : 0;
        if (length) body = ["{", ...body.slice(0, length), "}", ...body.slice(length)];
        for (let i = body.length - 1; i >= 0; i--) rest.push(body[i]);
        continue;
      }
      if (/^[A-Za-z@]/.test(token) && /^\\[A-Za-z@]+$/.test(out.at(-1) || "")) out.push(" ");
      out.push(token);
      if (blank(token)) continue;
      const before = last;
      last = token;
      script = token === "^" || token === "_";
      if (token === "{" || (token === "[" && group.option)) groups.push({closing: token === "{" ? "}" : "]", owed: 0, option: false});
      else if (token === group.closing) {
        groups.pop();
        if (token === "}" && groups.at(-1).owed) groups.at(-1).owed--;
        groups.at(-1).option = false;
      } else if (ARGUMENTS.has(token)) Object.assign(group, {owed: ARGUMENTS.get(token), option: OPTIONAL.has(token)});
      else if (group.owed && !(token === "*" && STARRED.has(before))) Object.assign(group, {owed: group.owed - 1, option: false});
    }
    return out.join("");
  }
  // The formula SOURCE as it reads with the macros of SCOPE and its own; its definitions are OWNER's.
  function expand(source, scope = NONE, owner = OWNER.agent) {
    const names = controls(source);
    if (!names.some(name => defining(name) || scope.has(name))) return {tex: source, definitions: [], fault: null, name: ""};
    const definitions = all(source), parts = [];
    let offset = 0;
    try {
      for (const one of definitions) {
        parts.push(expanded(source.slice(offset, one.start), scope));
        scope = scope.with([one], owner);
        offset = one.end;
        if (!one.macro) throw new Refused(FAULT.unusable, one.name);
      }
      parts.push(expanded(source.slice(offset), scope));
    } catch (err) {
      if (!(err instanceof Refused)) throw err;
      return {tex: source, definitions, fault: err.fault, name: err.name};
    }
    return {tex: parts.join(""), definitions, fault: null, name: ""};
  }
  // What the files of a manuscript define, wherever they do.
  const manuscript = sources => sources.reduce((scope, source) =>
    scope.with(all(String(source || "").replace(/(?<!\\)%[^\n]*/g, "")), OWNER.shared), NONE);
  const reason = ({fault, name}) => fault[0].toUpperCase() + fault.slice(1) + (name ? ": " + name : "");
  return {LIMITS, FAULT, OWNER, NONE, DEFINES, Scope, all, line, opens, expand, manuscript, reason, builtIn};
})();
