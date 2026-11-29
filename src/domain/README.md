# domain specific server config tool

Since UniTAO Server Config is for configuration of vms.
for vm of specific domain purpose. it require communication through host rest API and special action.

for custom purpose, usually, it should be built with the vm image.

but here we use wireguard as sample purpose to show how the communication is used.

## domain tool - wireguard

 - To help comunicate through host rest service
   - post wireguard public key for client to consume
   - receive assigned wireguard VPN network settings
   - receive peer info.
    - peer public key
    - peer psk(PreShared Key)
    - peer route
    - assign ip to peer
 - Setup NAT and route according to given route instruction





## domain tool - auto-route

 - Keep static routes on the VM in sync with `routes.json` (add missing, fix wrong, restore deleted)
 - Long-running service: reacts to `ip monitor` events, with a periodic fallback check
 - See [auto-route/README.md](auto-route/README.md) for config format, deploy (`deploy.sh` / `install.sh`) and operations
