# Managing Microfrontends Security

> Source: [Vercel Docs — Managing microfrontends security](https://vercel.com/docs/microfrontends/managing-microfrontends/security)

How [Deployment Protection](https://vercel.com/docs/deployment-protection) and [Vercel Firewall](https://vercel.com/docs/vercel-firewall) apply to each microfrontend application.

## Deployment Protection and microfrontends

The **default application** protects the whole group. Child applications use microfrontends routing on their own domains and deployment URLs too, so:

- The default application's [Deployment Protection](https://vercel.com/docs/deployment-protection) is the **only** one that verifies requests, on every domain of the group, including child domains. Only its bypass secrets open paths it serves.
- A child application's Deployment Protection **does not restrict** its paths. Do not rely on it to keep child content private. Paths served by a child also accept that child's automation bypass secret.
- **Exception:** a child with Microfrontends Routing disabled serves every path itself, and only its own Deployment Protection and WAF apply there. The default application's Passport does not cover those domains.

### Recommended configuration

Set the protection you need on the **default application**. If any child has Microfrontends Routing disabled, protect that child separately.

### Passport

Passport is configured only on the **default application**; its configuration protects every child path. Child applications cannot have an independent [Passport](https://vercel.com/docs/passport) connection while they belong to the group — remove a child from the group first to configure Passport on it directly. It covers child domains too, except those of a child with Microfrontends Routing disabled. The default application handles the `/.well-known/vercel/passport/callback` request before application routing, so neither application needs to implement the callback path.

## Vercel Firewall and microfrontends

- The [platform-wide firewall](https://vercel.com/docs/vercel-firewall#platform-wide-firewall) is applied to all requests.
- The customizable [Web Application Firewall (WAF)](https://vercel.com/docs/vercel-firewall/vercel-waf):
  - The **default application's** WAF applies to every request of the group, on any of its domains.
  - Requests to paths served by a child are **additionally** checked by that **child application's** WAF.
  - A child with Microfrontends Routing disabled is checked only by its own WAF.

This covers the entire [Vercel WAF](https://vercel.com/docs/vercel-firewall/vercel-waf), including [Custom Rules](https://vercel.com/docs/vercel-firewall/vercel-waf/custom-rules), [IP Blocking](https://vercel.com/docs/vercel-firewall/vercel-waf/ip-blocking), [WAF Managed Rulesets](https://vercel.com/docs/vercel-firewall/vercel-waf/managed-rulesets), and [Attack Mode](https://vercel.com/docs/vercel-firewall/attack-mode).

### Managing the WAF

- A rule that applies to **all** requests to a microfrontend → use the **default application's** WAF.
- A rule that applies **only** to a child application's paths → use the **child project's** WAF.
