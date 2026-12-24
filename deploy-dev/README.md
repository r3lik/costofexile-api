# dev.costofexile.com

A password-protected preview of the website for friends to test, served from the droplet (GitHub Pages can't
password-protect a site). It shows the `dev` branch of r3lik/costofexile.

- **git-sync** pulls the `dev` branch from GitHub every 60 s into a shared folder (public repo, no credentials).
- **nginx** serves that folder. `/data/` (the hourly price files, which aren't in git) is fetched from the live
  site, so dev always has today's prices.
- **Traefik** asks for a username and password before anything reaches nginx (HTTP basic auth over HTTPS).
  The login lives in the Secret `dev-auth`, created by hand, never in git:

```
htpasswd=$(printf '%s:%s\n' USER "$(openssl passwd -apr1 'PASSWORD')")
kubectl -n costofexile-dev create secret generic dev-auth --from-literal=users="$htpasswd"
kubectl apply -k deploy-dev/
```

Publishing to dev: push to the `dev` branch; it shows up within a minute. Analytics never load on dev.
