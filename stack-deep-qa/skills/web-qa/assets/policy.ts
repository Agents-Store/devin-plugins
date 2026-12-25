// The browser origin policy: the same algorithm as origins.allowed() in scripts/origins.py, step for step.
// Erasable TypeScript only (no enums, namespaces or parameter properties): Node strips the types as they are.
// A policy is the JSON that `origins.py build` writes. This file is copied into every spec project.

export type Origin = { scheme: string; host: string; port: number | string };

export type Policy = {
  schema?: string;
  targets: Origin[];
  third_party: Origin[];
  read_only_targets?: Origin[]; // scope targets that are in third_party only because the scope lets the run observe them (production without mutate)
  third_party_methods?: string[];
  host_resolver_rules?: string;
  service_workers?: string;
  skipped?: unknown[];
};

type Parsed = { scheme: string; host: string; port: number };

const READ_METHODS = ['GET', 'HEAD', 'OPTIONS'];
const DEFAULT_PORTS: Record<string, number> = { http: 80, ws: 80, https: 443, wss: 443 };
const SCHEME_RE = /^([A-Za-z][A-Za-z0-9+.-]*):/;
const HOST_RE = /^[a-z0-9._-]+$/;
const IPV6_RE = /^[0-9a-f:.]+$/;
const PORT_RE = /^[0-9]{1,5}$/;

// scheme, host and port of an http, https, ws or wss URL; null for anything else, or for a URL that a browser
// and this parser could read differently: control characters, spaces, backslashes, non-ASCII, odd hosts.
export function parseOrigin(url: string): Parsed | null {
  const found = SCHEME_RE.exec(url);
  if (!found) return null;
  const scheme = found[1].toLowerCase();
  if (!(scheme in DEFAULT_PORTS)) return null;
  for (let i = 0; i < url.length; i++) {
    const code = url.charCodeAt(i);
    if (code <= 0x20 || code >= 0x7f || code === 0x5c) return null;
  }
  const rest = url.slice(found[0].length);
  if (!rest.startsWith('//')) return null;
  const netloc = rest.slice(2).split(/[/?#]/, 1)[0];
  const hostPort = netloc.slice(netloc.lastIndexOf('@') + 1);
  let host: string;
  let portText: string;
  if (hostPort.startsWith('[')) {
    const end = hostPort.indexOf(']');
    if (end < 0) return null;
    host = hostPort.slice(1, end).toLowerCase();
    const tail = hostPort.slice(end + 1);
    if (tail !== '' && !tail.startsWith(':')) return null;
    portText = tail.slice(1);
    if (!IPV6_RE.test(host) || !host.includes(':')) return null;
  } else {
    const colon = hostPort.indexOf(':');
    host = (colon < 0 ? hostPort : hostPort.slice(0, colon)).toLowerCase();
    portText = colon < 0 ? '' : hostPort.slice(colon + 1);
    if (host.endsWith('.')) host = host.slice(0, -1);
    if (!HOST_RE.test(host)) return null;
  }
  let port = DEFAULT_PORTS[scheme];
  if (portText !== '') {
    if (!PORT_RE.test(portText)) return null;
    port = Number(portText);
    if (port < 1 || port > 65535) return null;
  }
  return { scheme, host, port };
}

function matches(entry: Origin, origin: Parsed): boolean {
  const scheme = origin.scheme === 'ws' ? 'http' : origin.scheme === 'wss' ? 'https' : origin.scheme;
  return (
    (entry.scheme === '*' || entry.scheme === scheme) &&
    (entry.port === '*' || entry.port === origin.port) &&
    entry.host === origin.host
  );
}

export function allowed(policy: Policy, url: string, method: string = 'GET'): boolean {
  if (typeof url !== 'string') return false;
  const found = SCHEME_RE.exec(url);
  if (!found) return false;
  const scheme = found[1].toLowerCase();
  if (scheme === 'data' || scheme === 'blob') return true;
  if (scheme === 'about') return url === 'about:blank';
  const origin = parseOrigin(url);
  if (!origin) return false;
  if (policy.targets.some((entry) => matches(entry, origin))) return true;
  const reads = (policy.third_party_methods ?? READ_METHODS).map((m) => m.toUpperCase());
  return policy.third_party.some((entry) => matches(entry, origin)) && reads.includes(String(method).toUpperCase());
}
