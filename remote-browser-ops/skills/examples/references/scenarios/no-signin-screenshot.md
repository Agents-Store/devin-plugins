# No sign-in: render and screenshot a public page

```bash
rbrowser start --name shots --no-tunnel --url https://example.com/
```

```
screen:   none (--no-tunnel): nobody can sign in to this browser
```

```bash
rbrowser drive shots text
rbrowser drive shots shot example-home
rbrowser drive shots goto https://example.org/
rbrowser drive shots shot example-org
rbrowser path shots
rbrowser stop shots
```

`rbrowser path shots` prints the work directory; the screenshots are in its `shots` folder. Copy what you need out of
it before the stop: the stop deletes it.
