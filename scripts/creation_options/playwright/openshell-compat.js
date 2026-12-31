// Loaded into Node.js processes through NODE_OPTIONS to adapt Playwright to OpenShell's seccomp filter.
const childProcess = require('node:child_process');
const fs = require('node:fs');
const { syncBuiltinESMExports } = require('node:module');

function members(group, descendants) {
  const processes = [];
  for (const name of fs.readdirSync('/proc')) {
    if (!/^\d+$/.test(name)) continue;
    try {
      // "pid (comm) state ppid pgrp": comm may itself contain spaces and parentheses.
      const stat = fs.readFileSync(`/proc/${name}/stat`, 'utf8');
      const [, parent, pgrp] = stat.slice(stat.lastIndexOf(')') + 2).split(' ').map(Number);
      processes.push({ pid: Number(name), parent, pgrp });
    } catch {}
  }
  const found = new Set(processes.filter((p) => p.pgrp === group).map((p) => p.pid));
  // A Set also visits the entries added while iterating it.
  if (descendants) {
    for (const pid of found) {
      for (const p of processes) if (p.parent === pid) found.add(p.pid);
    }
  }
  return [...found];
}

// The sandbox refuses process group signals, so signal the members one at a time.
const kill = process.kill;
process.kill = function (pid, signal) {
  try {
    return kill.call(this, pid, signal);
  } catch (error) {
    if (error.code !== 'EPERM' || !(pid < -1)) throw error;
    // pnpm runs scripts in a group of their own and cannot forward a forced kill to it.
    const group = members(-pid, signal === 'SIGKILL' || signal === 9);
    if (!group.length) throw Object.assign(error, { code: 'ESRCH' });
    let sent = false;
    for (const member of group) {
      try {
        sent = kill.call(this, member, signal);
      } catch {}
    }
    if (!sent) throw error;
    return true;
  }
};

// Chromium cannot start its zygote or its own sandbox here.
const spawn = childProcess.spawn;
childProcess.spawn = function (file, args, ...rest) {
  if (/\/(chrome-headless-shell|headless_shell|chrome-linux(64)?\/chrome)$/.test(file)
      && Array.isArray(args) && !args.includes('--no-zygote')) {
    args = ['--no-zygote', '--no-sandbox', ...args];
  }
  return spawn.call(this, file, args, ...rest);
};
syncBuiltinESMExports();
