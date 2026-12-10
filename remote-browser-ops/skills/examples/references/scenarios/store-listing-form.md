# Store listing form

The person asks: «update the short description of Acme Notes in the developer console; I sign in with 2FA».

## 1. Start

```bash
rbrowser start --name listing --allowed-mail person@example.com --url https://console.example.com/ --lang en-US
```

```
session:  listing
label:    rbo.session=listing-3fa9c2
screen:   https://<random-words>.trycloudflare.com  (e-mail gate on; the person enters an allowed address, then the code from the e-mail, then the screen login: rbrowser link listing)
drive:    rbrowser drive listing tabs
stop:     rbrowser stop listing   (expires on its own after 4 h when rbrowser is next used; 0 = never)
```

## 2. Hand over, in plain words

```bash
rbrowser link listing --password
```

Agent to the person:

> Open this address, enter your e-mail address `person@example.com`, then the code that arrives there, then login
> `signin` and the password below. You will see a Chrome window: sign in to the console
> there as usual, with your own password and the code on your phone. Write «signed in» when you see the console's
> first page. The link plus the password give full control of a browser signed in as you: do not share them. I remove
> the browser when we are done.

## 3. After «signed in»

```bash
rbrowser drive listing tabs
```

```
0	https://console.example.com/apps	Apps - Console
```

The address is not the sign-in page any more. Then:

```bash
rbrowser drive listing goto https://console.example.com/apps/acme-notes/listing
rbrowser drive listing aria main
```

The snapshot shows `textbox "Short description"` and a button `Save` inside the section `Store listing`.

## 4. Change and verify

```bash
rbrowser drive listing type "Short description" "Notes that stay in sync on every device"
```

```
OK value (1 field): Notes that stay in sync on every device
URL https://console.example.com/apps/acme-notes/listing
```

```bash
rbrowser drive listing clickin "Store listing" "Save"
rbrowser drive listing waitfor "Saved"
rbrowser drive listing shot listing-saved
```

```
SHOT <state dir>/listing/w/shots/listing-saved.png
```

Agent opens the screenshot with `Read` and tells the person: «The short description is now "Notes that stay in sync on
every device" and the console shows "Saved".»

## 5. Stop

```bash
rbrowser stop listing
```

```
stopped listing (listing-3fa9c2): containers removed, session directory deleted
```

Agent: «Done. The browser and your sign-in are gone from the server.»
