# Linking machines over Thunderbolt

Cloister benchmarks LLM setups that are spread over several machines. The machines
need a fast private link between them. A Thunderbolt cable gives you one: Linux can
run an ordinary IP network over it.

This guide sets that link up by hand. There is no setup script.

## Status of this guide

- **Tested:** two machines, one cable. Both run Pop!_OS 24.04 (kernel 6.18,
  NetworkManager 1.46, bolt 0.9.7) and have Thunderbolt 4 ports.
- **Untested:** everything else. That includes more than two machines, several cables
  between the same two machines, Thunderbolt 3, USB4-only ports, and other
  distributions. Those parts come from documentation and from other people's reports.
  Each one is marked **Untested** and names its source. The sources are listed at the
  end.
- The commands in section 2 reproduce the settings that are in use on the tested pair.
  They were read back from the working laptop. The `nmcli connection add` lines were
  checked with `nmcli --offline`, which only prints the resulting profile. They were
  not re-run against the live system. The second machine was not inspected for this
  guide. Its profile is assumed to mirror the laptop's, with the other address.

Addresses, user names and machine names below are placeholders: `user`, `machine-a`,
`machine-b`, `10.10.x.x`.

## 1. What you need

- **A Thunderbolt 3, Thunderbolt 4 or USB4 port on each machine.** Not every USB-C
  shaped port is one. You need one free port per cable.
- **A cable that carries Thunderbolt data.** A cable that only charges, or only does
  USB 2 or USB 3, is not expected to work (untested).
- **Linux with the `thunderbolt_net` module.** Check with `modinfo thunderbolt_net`.
  It should print a description like `Thunderbolt/USB4 network driver`.
- **NetworkManager.** Check with `nmcli --version`.
- **For Cloister:** an SSH server on every machine that Cloister starts model servers
  on, and Docker on every machine that serves models, usable by an ordinary user
  without sudo.

### What speed to expect

The tested pair gave:

- a 40 Gb/s link: the kernel reported 2 lanes at 20 Gb/s each, in both directions
- 23.5 Gbit/s over TCP
- 0.28 ms round trip
- with the default MTU of 1500

TCP throughput is below the 40 Gb/s line rate. This is what can be sourced about why:

- 40 Gb/s is the raw rate of the cable, not a promise for IP traffic. Intel's own
  figure for Thunderbolt networking on Thunderbolt 4 is "up to 20Gbps" (Thunderbolt
  Share product brief, a Windows product).
- The Linux driver uses one transmit ring and one receive ring per interface (kernel
  driver source). On the tested laptop `ip -d link show thunderbolt0` shows
  `numtxqueues 1 numrxqueues 1`. So the work is not spread over several CPU cores.
  This is a likely cause. It was not measured here.
- Other people report 13 to 26 Gbit/s with `iperf3` on Thunderbolt 4 hardware (the
  community guides under Sources). Some of them raise the MTU to 65520. The driver
  allows up to 65522. A larger MTU is **untested** here. If you try it, set the same
  value on both ends (`802-3-ethernet.mtu` in the profile).

## 2. Two machines, step by step

In this section:

- `machine-a` runs Cloister. Address `10.10.10.2`.
- `machine-b` serves models. Address `10.10.10.1`.
- The subnet is `10.10.10.0/30`. A /30 has exactly two usable addresses, which fits a
  single cable.

### Step 1. Load the module (sudo, both machines)

```bash
sudo modprobe thunderbolt_net
echo thunderbolt_net | sudo tee /etc/modules-load.d/thunderbolt-net.conf
```

The first line loads the module now. The second makes it load at every boot.

Good result:

```bash
lsmod | grep thunderbolt
```

```
thunderbolt_net        49152  0
thunderbolt           540672  2 thunderbolt_net,typec
```

Notes:

- The kernel documentation says that between two Linux machines it is enough to load
  the module on one of them. The other one then loads it by itself.
- NetworkManager ships a udev rule that loads the module when another host is plugged
  in (`/usr/lib/udev/rules.d/90-nm-thunderbolt.rules` on the tested laptop). So this
  step may be unnecessary on your system. The tested pair has the persistent file on
  both machines anyway.

### Step 2. Plug in the cable (no sudo)

Connect a Thunderbolt port on `machine-a` to a Thunderbolt port on `machine-b`. Both
machines must be switched on. Wait about five seconds.

Good result: a new interface named `thunderbolt0` on each machine.

```bash
ip -br link show dev thunderbolt0
```

```
thunderbolt0     UP             02:xx:xx:xx:xx:xx <BROADCAST,MULTICAST,UP,LOWER_UP>
```

This output is from the working link. Before step 4 the state may read differently
(not checked). What matters here is that the interface exists.

The kernel log shows the other machine arriving (this may need sudo on your system):

```bash
journalctl -k | grep -i thunderbolt | tail
```

```
thunderbolt 0-1: new host found, vendor=0x1d6b device=0x4
thunderbolt 0-1: Linux machine-b
```

Check the link speed:

```bash
grep . /sys/bus/thunderbolt/devices/*/rx_speed /sys/bus/thunderbolt/devices/*/rx_lanes
```

```
/sys/bus/thunderbolt/devices/0-1/rx_speed:20.0 Gb/s
/sys/bus/thunderbolt/devices/0-1/rx_lanes:2
```

The speed is per lane. 2 lanes at 20 Gb/s is a 40 Gb/s link. The name `0-1` depends on
the port and can differ on your machine.

### Step 3. Device authorization (only if the system asks)

On the tested pair nothing had to be authorized. While the link was up:

- `boltctl list` printed nothing.
- `boltctl list -a` showed only the machine's own controller, with
  `status: authorized`.
- `boltctl domains` showed `security: iommu+user`.

So with this security level, a directly connected Linux host needed no approval.

If your desktop asks you to authorize a Thunderbolt device, or `boltctl list` shows a
device whose status is not `authorized`, enroll it. This is **untested** here and comes
from the `boltctl` manual page:

```bash
boltctl list
boltctl enroll <uuid-from-the-list>
```

`enroll` authorizes the device and remembers it, so it is authorized automatically the
next time. It asks for an administrator password (bolt's policy file on the tested
laptop requires it).

### Step 4. Create the connection profile (both machines)

On the tested laptop this works without sudo in a desktop session
(`nmcli general permissions` shows `settings.modify.system yes`). Over SSH, or on
another system, put `sudo` in front.

On `machine-a`:

```bash
nmcli connection add type ethernet con-name tb-cluster ifname thunderbolt0 \
  ipv4.method manual ipv4.addresses 10.10.10.2/30 ipv4.never-default yes \
  ipv6.method link-local \
  connection.autoconnect yes connection.autoconnect-priority 10
```

On `machine-b`, the same with the other address:

```bash
nmcli connection add type ethernet con-name tb-cluster ifname thunderbolt0 \
  ipv4.method manual ipv4.addresses 10.10.10.1/30 ipv4.never-default yes \
  ipv6.method link-local \
  connection.autoconnect yes connection.autoconnect-priority 10
```

What the parts mean:

| Part | Meaning |
|---|---|
| `type ethernet` | NetworkManager treats the Thunderbolt interface as wired Ethernet. |
| `con-name tb-cluster` | The name of the profile. |
| `ifname thunderbolt0` | The profile applies only to the interface with this name. |
| `ipv4.method manual`, `ipv4.addresses` | A fixed address. No DHCP. |
| `ipv4.never-default yes` | This link never becomes the default route. No gateway is set. |
| `ipv6.method link-local` | Only an automatic link-local IPv6 address. No other IPv6 setup. |
| `connection.autoconnect yes` | The profile comes up by itself when the interface appears. |
| `connection.autoconnect-priority 10` | Only matters if more than one profile fits the interface. Then the higher number wins. |

The MTU is not set. It stays at the default of 1500.

Then bring it up, if it did not come up by itself:

```bash
nmcli connection up tb-cluster
```

Good result: `Connection successfully activated ...`

Where the profile is stored: on Ubuntu 23.10 and later, and on Pop!_OS 24.04,
NetworkManager stores it as `/etc/netplan/90-NM-<uuid>.yaml` and generates a copy under
`/run/NetworkManager/system-connections/`. On other distributions it is normally
`/etc/NetworkManager/system-connections/tb-cluster.nmconnection`.

### Step 5. Verify (no sudo)

On each machine:

```bash
nmcli device status | grep thunderbolt
```

```
thunderbolt0         ethernet  connected               tb-cluster
```

```bash
ip -br addr show dev thunderbolt0
```

```
thunderbolt0     UP             10.10.10.2/30 fe80::xxxx:xxxx:xxxx:xxxx/64
```

```bash
ip route show dev thunderbolt0
```

```
10.10.10.0/30 proto kernel scope link src 10.10.10.2 metric 100
```

The default route must not use the link. This must print nothing:

```bash
ip route show default | grep thunderbolt
```

From `machine-a`, reach `machine-b`:

```bash
ping -c 3 10.10.10.1
```

Good result: `0% packet loss`. The tested pair has a round trip of 0.28 ms.

Optional throughput test with `iperf3`. It needs `sudo apt install iperf3` on both
machines. If the installer asks whether to start iperf3 as a daemon, answer no. Do not
run this while a benchmark is running: it loads the link and the CPU.

On `machine-b`:

```bash
iperf3 -s -B 10.10.10.1 -1
```

On `machine-a`:

```bash
iperf3 -c 10.10.10.1
```

`-B` makes the server listen only on the Thunderbolt address. `-1` makes it exit after
one test. The tested pair reached 23.5 Gbit/s over TCP.

### Step 6. Set up the SSH key (on `machine-a`)

Cloister starts the model servers on other machines over SSH. It logs in as an
ordinary user. It does not use sudo. The login must work without a password prompt.

`machine-b` needs an SSH server. If it has none (sudo, on `machine-b`):

```bash
sudo apt install openssh-server
```

On `machine-a`, create a key if you have none, then install it on `machine-b`:

```bash
ssh-keygen -t ed25519
ssh-copy-id user@10.10.10.1
```

`ssh-copy-id` asks once whether to trust the new host, and once for the password of
`user` on `machine-b`.

Good result: this prints `ok` and asks for nothing.

```bash
ssh -o BatchMode=yes user@10.10.10.1 true && echo ok
```

### Step 7. Confirm Docker runs without sudo

Model servers run in Docker. The SSH user must be able to run Docker without sudo.

From `machine-a`:

```bash
ssh -o BatchMode=yes user@10.10.10.1 docker ps
```

Good result: a header line starting with `CONTAINER ID`, and no `permission denied`.

Check `machine-a` itself the same way with plain `docker ps`.

If you get `permission denied` (sudo, on the machine in question):

```bash
sudo usermod -aG docker user
```

Then log out and in again on that machine. Docker's documentation warns that the
`docker` group grants root-level privileges to its members.

## 3. Any number of machines

**Untested.** Only the two-machine case in section 2 was actually run. This section
comes from the kernel's Thunderbolt documentation, the driver source, the
NetworkManager manual pages, Docker's documentation and community reports (see
Sources).

The basic fact: Thunderbolt networking is point-to-point. One cable links exactly two
machines. The kernel creates one network interface per Thunderbolt port in use, named
`thunderbolt0`, `thunderbolt1` and so on (kernel documentation).

### Hub layout

One machine, the hub, has one cable to each other machine. The hub needs one free
Thunderbolt port per other machine. That limits how many machines you can link.

Cloister runs on one machine. It starts model servers on the other machines over SSH
and calls them over the link. So that machine has to reach every other machine
directly. **Make the machine that runs Cloister the hub.** Then no routing is needed.

Give each cable its own small subnet: `10.10.N.0/30`, a new `N` for each cable. On
every cable the hub takes `.2` and the other machine takes `.1`. The tested pair is the
case `N = 10`.

| Cable | Subnet | Hub address | Other machine | Its address |
|---|---|---|---|---|
| 1 | `10.10.10.0/30` | `10.10.10.2` | `machine-b` | `10.10.10.1` |
| 2 | `10.10.11.0/30` | `10.10.11.2` | `machine-c` | `10.10.11.1` |
| 3 | `10.10.12.0/30` | `10.10.12.2` | `machine-d` | `10.10.12.1` |

A `/24` per cable works the same way. A `/30` just makes it obvious that there are only
two ends.

**On each non-hub machine:** follow section 2 as `machine-b`, with that machine's own
address. It has a single Thunderbolt link, so `ifname thunderbolt0` is fine.

**On the hub:** one profile per cable. There is a catch. The interface names are handed
out in the order the links appear (the driver asks for `thunderbolt%d`). So which cable
is `thunderbolt0` can change with the plug order or after a reboot. The NetworkManager
manual warns against binding a profile to an interface name in that situation.

One way to pin a profile to a physical port is to bind it to the port's MAC address
instead of the name. The driver derives the MAC address from the port number and the
machine's own Thunderbolt ID (driver source), so each port should keep its own
address. On the tested laptop NetworkManager reports that address as the permanent
one, which is what `802-3-ethernet.mac-address` matches on. This was not tried.

Plug in one cable at a time, so you know which interface is which. For each one, read
its MAC address:

```bash
cat /sys/class/net/thunderbolt1/address
```

Then create the profile for that cable, with the address from the table:

```bash
nmcli connection add type ethernet con-name tb-cluster-11 \
  802-3-ethernet.mac-address 02:xx:xx:xx:xx:xx \
  ipv4.method manual ipv4.addresses 10.10.11.2/30 ipv4.never-default yes \
  ipv6.method link-local \
  connection.autoconnect yes connection.autoconnect-priority 10
```

A profile bound this way belongs to the hub's port, not to the cable. Each cable then
has to go back into the same hub port.

Repeat steps 5 to 7 of section 2 for every non-hub machine.

### What the hub layout means

- The hub reaches every machine.
- A non-hub machine reaches only the hub. `machine-b` cannot reach `machine-c`.
- For Cloister that is enough, as long as Cloister runs on the hub.

If non-hub machines must reach each other, the hub has to pass traffic along. There are
two ways. Both are **untested**, and neither is needed for the layout above.

**Routing through the hub.** Three things are needed:

1. IP forwarding on the hub: `sudo sysctl -w net.ipv4.ip_forward=1`. A machine that
   runs Docker already has it on. On the tested laptop it reads `1`.
2. On each non-hub machine, a route to the other subnets through the hub. Example for
   `machine-c`:
   `nmcli connection modify tb-cluster +ipv4.routes "10.10.0.0/16 10.10.11.2"`
3. The hub's firewall must let the traffic through. Docker sets the forwarding policy
   to drop, which by its own documentation "will prevent your Docker host from acting
   as a router". See "Docker on a router" in the Docker documentation.

**A bridge on the hub.** The hub's Thunderbolt interfaces are joined into one bridge
and all machines share one subnet. No documentation was found that recommends this for
Thunderbolt. One kernel mailing list report measured very poor throughput in one
direction through a bridged Thunderbolt interface (4.82 Mbit/s, Linux 6.14.7). The
author of a three-machine community guide notes that bridging his two Thunderbolt
interfaces broke his setup. Treat it as an experiment.

### Daisy chains

A chain is `machine-a` to `machine-b` to `machine-c` and so on, each with a cable to
the next.

No documentation was found that says Linux passes network traffic through a middle
machine at the Thunderbolt level. The kernel documentation describes links between two
hosts, with one interface per port. So read a chain as a row of separate two-machine
links:

- Each machine reaches only its direct neighbours.
- A middle machine has two interfaces and is in effect a small hub.
- Reaching a machine further down the chain needs routing through every machine in
  between, as described above.

A chain of three with Cloister on the middle machine is the same as a hub with two
cables. A longer chain cannot give the Cloister machine a direct link to every other
machine.

Two machines linked through a Thunderbolt dock or hub instead of a direct cable: not
verified for Linux.

### Other people's multi-machine setups

These exist and are listed under Sources. They use other systems and other tools than
this guide, and none of it was tried here:

- Three machines in a ring on Proxmox, with a routing daemon (FRR).
- Three machines, each cabled to both others, on Talos Linux, with fixed routes.

## 4. Several cables between the same two machines

**Untested.** Sources: the kernel's Thunderbolt and bonding documentation, a thread on
the kernel's netdev mailing list from November 2025, and the driver source.

What can be said:

- A single cable already runs two lanes side by side. That is the `rx_lanes: 2` in
  section 2.
- Each extra cable shows up as its own interface on both machines (`thunderbolt0`,
  `thunderbolt1`), because the kernel creates one interface per port.
- Whether two cables carry more than one cable is not established. See the figure at
  the end of this section.

**Separate subnet per cable.** This is the hub layout of section 3 with both cables
going to the same machine. For example `10.10.10.0/30` on the first cable and
`10.10.11.0/30` on the second. Bind the profiles to the ports by MAC address on both
machines, as shown for the hub. A connection then uses the cable whose address it
targets. A model server that listens on `10.10.10.1` is reached over the first cable
only.

**Bonding.** Linux can join several interfaces into one bonded interface with one
address.

- On the mailing list, a user bonded `thunderbolt0` and `thunderbolt1` between an
  Ubuntu 24.04 and a Debian 13 machine. The `active-backup` mode worked. That mode
  uses one cable at a time. It gives a spare, not more speed.
- The `802.3ad` mode failed for him. The driver could not change its MAC address and
  did not report a link speed. The maintainer's reply: "It was never even supported."
  Patches for both were posted in that thread. The current upstream driver source
  contains both changes.
- Kernel 6.18.7 on the tested laptop does not report a link speed for the interface
  (`cat /sys/class/net/thunderbolt0/speed` fails with `Invalid argument`). Check the
  same on your kernel before you try `802.3ad`.
- With the patches, the same user measured about 19 Gbit/s in total with `iperf3`
  over the two bonded links. That is on different hardware, so it does not compare
  directly with the single-cable figure in section 1.
- The kernel's bonding documentation says that in `802.3ad` mode "no single connection
  will be able to utilize more than a single interface's worth of bandwidth". Only the
  `balance-rr` mode spreads one TCP connection over several interfaces, and it
  delivers packets out of order. No report of `balance-rr` over Thunderbolt was found.

The `nmcli` commands for a bond are in `man nmcli-examples` ("Adding a bonding master
and two slave connection profiles"). They were not tried on Thunderbolt interfaces.

### How Cloister uses separate-subnet cables: lanes

**Untested on real hardware.** This part of Cloister was built and unit-tested with a
single cable connected. Nothing below has been run over two cables.

Cloister can use the separate-subnet layout above. It does not need bonding. Each cable
is a *lane*:

- In `cluster.toml` a machine with several cables lists one address per cable (section
  7). The first is lane 0, the next lane 1, and so on.
- Every model server on that machine is published on every one of its addresses.
- Each server port on that machine gets one lane. The machine's ports are taken in the
  order they first appear in `cluster.toml` and dealt out over the lanes in turn. With
  two cables and the example servers, the writer (port 8090) is on lane 0 and the
  planner (port 8091) on lane 1. `lane = <index>` on a server overrides this.
- A setup role calls its server on that lane's address, so each server's requests and
  replies travel over their own cable. That rests on the statement above that a
  connection uses the cable whose address it targets.
- `cloister cluster status` lists the lanes of each machine and the ports on them.

**A lane that is down when a run starts.** For a machine with more than one address,
Cloister asks the server's `/health` on its lane first and waits about two seconds. If
there is no answer it tries the machine's other addresses in order and uses the first
that answers. If none answers it keeps the lane's own address, and the run stops at its
usual start check. `results/<run>/cluster.json` records for each role the lane, the
address that was used and whether that was a fall-back. A machine with one address is
never asked this way.

**What it does not do:**

- **A cable pulled in the middle of a run is not handled.** The address is chosen once,
  at the start (and passed straight to the token meter so both use the exact same
  address). Calls to a server whose cable goes away fail until it is back (section 5),
  and the run does not switch to another cable.
- `ssh` uses the one address written in `ssh = "user@..."`. If that cable is down,
  `cloister cluster start`, `stop` and `status` fail for that machine even when another
  cable is up.
- Starting a server needs every cable of its machine. The server is published on
  every address in the list, and section 5 says a server can only be started on an
  address that exists. `cloister cluster start` also waits for the new server on its
  own lane's address only. Expected from section 5, not tested.

**Do not expect it to make inference faster.** What travels between the machines is
text. An estimate from sizes, not a measurement:

- A request that fills a 32,000-token slot is on the order of a hundred kilobytes, at a
  few bytes per token.
- A reply arrives token by token at the speed the model writes, tens to a few hundred
  tokens per second, each in a short line of text. That is well under one megabit per
  second.
- The tested single cable carried 23.5 Gbit/s (section 1).

So one cable is nowhere near full, and a second one does not shorten the wait for the
model. What lanes give is separation, each server's stream on its own cable, and a
spare path if a cable is down when a run starts. No measurement was found or made that
shows a speed gain for LLM requests from a second cable.

## 5. Machines that come and go

This is what the logs of the tested laptop show when the cable is pulled and plugged
back in.

**On unplug:**

- The kernel logs `thunderbolt 0-1: host disconnected`.
- The interface `thunderbolt0` is removed completely. It does not merely go down.
- The address (`10.10.10.2`) goes away with it.
- The `tb-cluster` profile stays stored. It is just not active.

**On replug:**

- The kernel logs `new host found` about five seconds after it notices the cable.
- A new `thunderbolt0` is created.
- NetworkManager activates `tb-cluster` on it by itself, because the profile has
  `autoconnect yes`. On the tested laptop this took about one second.
- No command is needed.

**What this means for model servers:**

- A server that listens on the Thunderbolt address can only be started while that
  address exists. So plug in the cable and check `ip -br addr show dev thunderbolt0`
  before you start servers on that address.
- Whether a server that was already running still answers after an unplug and replug
  was not tested. Check it, and restart it if it does not answer.
- A server on `127.0.0.1` does not depend on the cable.
- While a machine is unplugged, the others cannot reach its servers, and it cannot
  reach theirs.

If the cable goes into a different port after a replug: a profile bound with
`ifname thunderbolt0` should still apply, as long as it is the only Thunderbolt link
on that machine. A profile bound to a MAC address (section 3) applies only to its own
port.

## 6. Safety

**Bind model servers to the Thunderbolt address and to loopback only.** Never to the
LAN address, and never to all addresses.

- With Docker, name the address when you publish the port, in the form
  `-p 10.10.10.1:8090:8080`. Without an address Docker publishes the port on every
  address of the machine. Docker's documentation: "Publishing container ports is
  insecure by default."
- On the machine that runs Cloister, a local server listens on `127.0.0.1`, and on
  that machine's Thunderbolt address if other machines use it.

Check what is listening (no sudo). Use your own port number:

```bash
ss -ltn | grep 8090
```

Good result: only lines with `10.10.x.x:8090` or `127.0.0.1:8090`. A line with
`0.0.0.0:8090`, `*:8090` or `[::]:8090` means the server is open on every interface.
On the tested laptop this prints `10.10.10.2:8090` and `127.0.0.1:8090`.

**No gateway and no DNS on this link.** The profile in section 2 sets neither, and
`ipv4.never-default yes` keeps the default route away from it. Internet traffic keeps
using your normal network.

**Firewall.**

- With firewalld, a profile without `connection.zone` lands in the default zone. Do
  not move the link into a zone such as `trusted` without thought. That opens every
  service on the machine to whatever is plugged into the port.
- With ufw: Docker's documentation says published container ports are handled before
  ufw's rules, so ufw does not protect them. The bind address is what protects you.
- On the tested laptop the profile has no zone set and firewalld is not running. The
  firewall rules of the tested pair were not inspected.

**Other things to know.**

- Anything that listens on the Thunderbolt address can be reached by whichever machine
  is plugged into that port.
- An SSH server listens on all interfaces by default. Installing one in step 6 also
  opens SSH on the machine's other networks.
- Do not switch on IP forwarding (section 3) unless you need it.

## 7. Putting the addresses into Cloister

Cloister reads the machines from `cluster.toml` at the root of the repository. Copy
`cluster.example.toml` to `cluster.toml` and fill it in. That file shows where each
entry goes.

Two entries come from this guide:

- Each machine's `address`: its Thunderbolt address, for example `10.10.10.1`.
- For each remote machine, `ssh`: the login from step 6, in the form

  ```toml
  ssh = "user@10.10.10.1"
  ```

Use a Thunderbolt address in both.

`address` is one address, or a list of addresses for a machine with several cables.
The machine the benchmark runs on (the one without `ssh`) must be able to reach every
address of every other machine directly, without routing through a third machine.

**One cable to each machine.** This is section 2, and the hub layout of section 3.

- Each machine that has one cable: `address` is its end of that cable.
- Hub layout: run the benchmark on the hub. The hub has one cable per other machine,
  so it has several addresses. Enter one of them, or all of them as a list in any
  order. The hub talks to its own servers over `127.0.0.1`. Its `address` only says
  where its servers are also published, and a server can only be started while every
  address it is published on exists (section 5).

**Several cables between the benchmark machine and another machine.** These are the
lanes of section 4, with a separate subnet per cable. **Untested on real hardware:**
only one cable was connected when this was built.

- On the other machine, list its end of each cable. The order is the lane order: the
  first address is lane 0, the second lane 1. This list is what makes the lanes.
- On the benchmark machine, `address` does not affect the lanes. It only says where
  its own servers are also published. Enter one of its addresses, or its end of each
  cable in the same cable order.
- `ssh` names one of the other machine's addresses. Cloister's start, stop and status
  commands for that machine travel over that cable only.

Example for two cables, `10.10.10.0/30` on the first and `10.10.11.0/30` on the second:

```toml
[machines.machine-a]              # the benchmark runs here
address = ["10.10.10.2", "10.10.11.2"]

[machines.machine-b]
ssh = "user@10.10.10.1"
address = ["10.10.10.1", "10.10.11.1"]   # lane 0, lane 1
```

Which server uses which lane follows from the order of the servers in the file
(section 4, and the comments in `cluster.example.toml`). `cloister cluster status`
prints it. To choose yourself, put `lane = 0` or `lane = 1` on a server.

**Bonded cables (section 4)** have one address for the pair. Enter that one address.
Cloister then sees one lane and the bond decides which cable carries what.

What is not handled, in short: a cable pulled in the middle of a run, and the other
points listed in section 4. Lanes are not expected to make inference faster. Section 4
says why.

Only the two-machine, one-cable case has been run.

## 8. Troubleshooting

### No `thunderbolt0` interface appears

- Is the module loaded? `lsmod | grep thunderbolt_net`. If not, do step 1.
- Does the kernel see the other machine? `ls /sys/bus/thunderbolt/devices/`. On the
  tested laptop the other machine is the entry `0-1`, and its network service is
  `0-1.0`. `cat /sys/bus/thunderbolt/devices/0-1.0/key` prints `network`.
- Check the kernel log for `new host found`: `journalctl -k | grep -i thunderbolt`.
- Is the other machine switched on and fully started?
- Wait. On the tested laptop the interface shows up about five seconds after plugging
  in.
- If `/sys/bus/thunderbolt/devices/` is missing or empty, the kernel sees no
  Thunderbolt or USB4 controller. Check the port and the firmware settings (not
  verified here).

### The link runs at USB speed only

- Read `rx_speed` and `rx_lanes` as in step 2. A good Thunderbolt 4 link shows
  `20.0 Gb/s` and `2`.
- Lower values, or a single lane, point to the cable or the port (from other people's
  reports, not verified here). Try a cable that is marked for Thunderbolt 4 or for
  40 Gb/s, and try another port.
- If no host shows up at all with one cable but does with another, the first cable
  probably does not carry Thunderbolt data.

### Device not authorized

- `boltctl list` shows each device with its status.
- Enroll the device as in step 3: `boltctl enroll <uuid>`.
- `boltctl domains` shows the security level. The tested pair runs with `iommu+user`
  and needed no authorization for the other machine.

### The profile does not come up after replugging

- `nmcli device status`. Is there a `thunderbolt` line, and which connection is on it?
- Bring it up by hand: `nmcli connection up tb-cluster`. The error message usually
  names the cause.
- Has the interface name changed, for example to `thunderbolt1`? A profile with
  `ifname thunderbolt0` does not apply to it. This happens when more than one
  Thunderbolt link is in use. See the hub part of section 3.
- Is another profile on the interface? `nmcli -f NAME,DEVICE connection show --active`.
- Is the profile set to connect by itself?
  `nmcli -g connection.autoconnect connection show tb-cluster` must print `yes`.
- Check the other machine too. Each side needs its own active profile.

### Wrong port or wrong cable

- Not every USB-C port is a Thunderbolt port. Look for the lightning symbol next to
  the port, or check the machine's manual.
- A trap from the tested setup: the Thunderbolt cable was also the only display cable.
  It had to move between ports. The link comes back when the cable is plugged in
  again (section 5).
- If the cable also carries your display, plan which port does what before you start
  a long run.

## Other distributions

- Tested on Pop!_OS 24.04 only.
- Ubuntu 24.04 should be the same (untested).
- Any distribution that uses NetworkManager should accept the same `modprobe`,
  `nmcli` and `boltctl` commands (untested). The place where profiles are stored
  differs (step 4), and so do the package commands (`apt`).
- Distributions without NetworkManager need the same address settings in their own
  network configuration. That is not covered here.

## Sources

Kernel and driver:

- Kernel documentation, "USB4 and Thunderbolt", section "Networking over Thunderbolt
  cable": <https://docs.kernel.org/admin-guide/thunderbolt.html>
- Kernel sysfs description for Thunderbolt (`rx_speed`, `rx_lanes`, `security`,
  service `key`): <https://www.kernel.org/doc/Documentation/ABI/testing/sysfs-bus-thunderbolt>
- Driver source, `drivers/net/thunderbolt/main.c` (interface naming, MAC address,
  rings, MTU limit): <https://raw.githubusercontent.com/torvalds/linux/master/drivers/net/thunderbolt/main.c>
- Kernel bonding documentation: <https://docs.kernel.org/networking/bonding.html>

NetworkManager, netplan, bolt:

- NetworkManager settings reference (`nm-settings-nmcli`):
  <https://networkmanager.dev/docs/api/latest/nm-settings-nmcli.html>.
  Also the local manual pages `man nm-settings-nmcli` and `man nmcli-examples`
  (NetworkManager 1.46).
- Netplan documentation on NetworkManager storing profiles as
  `/etc/netplan/90-NM-<uuid>.yaml`: <https://netplan.readthedocs.io/en/stable/netplan-everywhere/>
- `boltctl`: the local manual page `man boltctl` (bolt 0.9.7).

Docker:

- "Linux post-installation steps" (the `docker` group):
  <https://docs.docker.com/engine/install/linux-postinstall/>
- "Packet filtering and firewalls" (ufw, "Docker on a router"):
  <https://docs.docker.com/engine/network/packet-filtering-firewalls/>
- "Port publishing and mapping": <https://docs.docker.com/engine/network/port-publishing/>

Speed:

- Intel, "Product Brief for Thunderbolt Share" ("up to 20Gbps on Thunderbolt 4"):
  <https://www.intel.com/content/www/us/en/support/articles/000101491/software.html>
- `iperf3` options: <https://software.es.net/iperf/invoking.html>

Mailing list threads and community reports (other people's setups, not checked here):

- netdev, "net: thunderbolt: missing ndo_set_mac_address breaks 802.3ad bonding",
  November 2025: <https://lkml.iu.edu/hypermail/linux/kernel/2511.2/05230.html> and
  <https://lists.openwall.net/netdev/2025/11/26/397>
- netdev, "Poor thunderbolt-net interface performance when bridged", May 2025:
  <https://lists.openwall.net/netdev/2025/05/23/105>
- Three machines in a ring on Proxmox:
  <https://gist.github.com/scyto/76e94832927a89d977ea989da157e9dc>
- Three machines on Talos Linux:
  <https://gist.github.com/gavinmcfall/ea6cb1233d3a300e9f44caf65a32d519>
- Two machines on Proxmox, with `iperf3` figures:
  <https://gist.github.com/geosp/80fbd39e617b7d1d9421683df4ea224a>
