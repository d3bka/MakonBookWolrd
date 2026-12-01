// Checks that the computer is fit for an exam. Pure helpers are exported for tests;
// the parts that run Windows commands take the command runner as an argument.

const REMOTE_TOOLS = [
  "anydesk.exe", "teamviewer.exe", "teamviewer_service.exe", "rustdesk.exe", "ammyy_admin.exe", "aa_v3.exe",
  "supremo.exe", "radmin.exe", "rserver3.exe", "vncserver.exe", "winvnc.exe", "tvnserver.exe",
  "chrome_remote_desktop_host.exe", "remoting_host.exe", "parsec.exe", "splashtop.exe", "srserver.exe",
  "zoom.exe", "obs64.exe", "obs32.exe", "discord.exe",
];

const VM_MARKERS = ["vmware", "virtualbox", "vbox", "qemu", "kvm", "hyper-v", "virtual machine", "parallels", "xen", "bochs"];

/** Process names (lower case) from `tasklist /FO CSV /NH` output. */
function parseTasklist(output) {
  const names = new Set();
  for (const line of String(output || "").split(/\r?\n/)) {
    const match = line.match(/^"([^"]+)"/);
    if (match) names.add(match[1].toLowerCase());
  }
  return names;
}

/** Remote-control or screen-sharing programs that are running. */
function findRemoteTools(processNames) {
  return REMOTE_TOOLS.filter((name) => processNames.has(name));
}

/** True when the manufacturer / model text looks like a virtual machine. */
function looksVirtual(text) {
  const value = String(text || "").toLowerCase();
  return VM_MARKERS.some((marker) => value.includes(marker));
}

/**
 * Full check. `run(command, args)` returns stdout; `displays` is the number of screens.
 * Returns {ok, problems: [{kind, message}]}.
 */
async function checkComputer({ run, displays, platform }) {
  const problems = [];
  if (displays > 1) {
    problems.push({ kind: "display_added", message: "Disconnect the second monitor or projector, then press Check again." });
  }
  if (platform === "win32") {
    try {
      const tools = findRemoteTools(parseTasklist(await run("tasklist", ["/FO", "CSV", "/NH"])));
      if (tools.length) {
        problems.push({ kind: "remote_tool", message: `Close these programs: ${tools.join(", ")}.` });
      }
    } catch (error) {
      // tasklist missing is not the student's fault: the teacher in the room still watches.
    }
    try {
      const system = await run("powershell", ["-NoProfile", "-Command",
        "(Get-CimInstance Win32_ComputerSystem | Select-Object -Property Manufacturer,Model | Format-List | Out-String)"]);
      if (looksVirtual(system)) {
        problems.push({ kind: "virtual_machine", message: "The exam cannot run in a virtual machine. Use a real computer." });
      }
    } catch (error) {
      // ignore: see above
    }
  }
  return { ok: problems.length === 0, problems };
}

module.exports = { REMOTE_TOOLS, parseTasklist, findRemoteTools, looksVirtual, checkComputer };
