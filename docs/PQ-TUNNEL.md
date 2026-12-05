# Quantum-resistant clinic network, run by Carino Support (draft spec)

**Status:** draft. Nothing here is built. The parts that exist today are marked
**(exists)**; everything else is to be built in carino-support and the licence
service (carino/beelink).

## Why

Studies and HL7 orders travel between a clinic's sites and to radiologists who
read remotely. Anyone who records that traffic now can keep it and try to
decrypt it later. Images stay sensitive for decades, so "record now, decrypt
later" with a future quantum computer is a real risk. DICOM-TLS and plain
WireGuard both agree their keys with elliptic curves, which a large enough
quantum computer would break.

WireGuard can also mix a 256-bit **pre-shared key** (PSK) into every handshake.
A symmetric key of that size is believed to resist quantum attacks, so traffic
recorded today stays private as long as the PSK stays secret. We configure
proven tools. We don't write cryptography of our own.

## Two networks, kept apart

| | Support network **(exists)** | Clinic network (new) |
|---|---|---|
| What for | Carino reaching a machine to support it | The clinic's own traffic: DICOM, HL7, the dashboard |
| Hub | Carino's (10.214.0.0/15) | The clinic's own machine, usually the Carino DICOM box |
| Members | Each supported machine, alone | The clinic's sites and its radiologists |
| Who can reach whom | Carino staff reach machines; customers reach nothing | Members reach the hub's services, as the clinic decides |
| Interface | `carino` | `carino-site` |

**Clinic data never goes through Carino.** If it did, studies would be decrypted
on Carino's server, and Carino would become a processor of patient data. The
Beelink would also become a single point of failure for clinical work.

## How Carino Support runs the clinic network

A new licence part, **Site network**, offered per licence and agreed to on each
machine like the other parts.

1. **Setting it up.** On the licence console, Carino names a site network for
   the tenant, picks its hub machine and adds members. Each machine joins on
   its next check-in.
2. **Keys.** Each machine makes its own key pair. Only the public half is sent
   **(exists, for the support network)**. The licence service makes one PSK per
   hub–member link and sends it in the check-in's answer, over TLS with the
   post-quantum key exchange X25519MLKEM768 **(exists; checked against
   licence.carino.systems on 2026-12-05)**. Nobody carries keys around.
3. **The hub** gets a second WireGuard interface, `carino-site`, with one peer
   per member. Carino Support's firewall rules on the hub:
   - allow DICOM (11112–11115), HL7 (2575) and the dashboard (8042) from the
     LAN and `carino-site` only, as the clinic chooses per port;
   - **block them on `carino`** (the support network) unless the clinic agrees
     otherwise, so Carino staff can reach the machine but not its patient data.
4. **Members** route only the hub's address through `carino-site`, never their
   internet traffic.
5. **Rotation.** The licence service issues a new PSK every month (proposed),
   with a switch time a day ahead. Both ends receive it on a check-in before
   then and switch at the same time. A site network needs check-ins at least
   every 6 hours, so the new key always arrives in time.
6. **Revocation.** Removing a member on the console takes it off the hub at the
   hub's next check-in. For an urgent case, the hub's own window (or the
   kiosk's menu) has **Remove now**, which works without reaching Carino.
7. **Monitoring.** The hub's check-in reports each member's latest handshake.
   The console marks a link that has gone quiet.
8. **Key register.** The licence database already records machines and their
   WireGuard public keys **(exists)**. It adds, for each link: when
   its PSK was issued and rotated, and when the member was removed. Keys are
   never shown, only dates and who made each change. This is the trail an
   auditor sees.

### When the licence runs out

The clinic network **keeps working**: Carino Support's rule is that nothing the
customer uses stops working without a licence. Keys stop rotating, new members
can't be added, and monitoring stops. Removing a member still works on the hub.

### Trusting Carino's server

The licence service knows every PSK and hands out every public key. Someone
who took it over could add a device of their own to a clinic's network. To
limit that:

- **New members need the clinic's OK.** The hub's window shows each new member
  (name, the person who added it, its public key's fingerprint) and adds it
  only after the clinic's administrator approves it. Rotation and removal need
  no approval.
- **Offline mode**, for clinics that won't trust Carino's server at all: the
  isolated organisations' (CISO) licences already work offline **(exists)**.
  There, keys go on a USB stick or a QR code shown on site, and each rotation is
  a visit. That costs more and is priced in.
- **Later, if asked for:** Rosenpass (MIT/Apache-2.0) on both ends renews the
  PSK every two minutes by itself, with a post-quantum key exchange, so it no
  longer depends on the licence service. It's pre-1.0 and its proofs are the
  developers' own, with no independent audit found: test it before offering it.

## Fixes the support network needs first

- **Appliances still on Headscale have no PSK.** Tailscale's protocol has no
  such option. Move Carino DICOM appliances to the WireGuard support network.
- **Its PSK never changes.** It's kept while the machine's WireGuard key stays
  the same. Rotate it the same way as the clinic network's.
- **DICOM ports are reachable from Carino staff devices** today if Carino DICOM
  listens on every interface and the computer's firewall allows the `carino`
  interface. The blocking rule in step 3 fixes that. Until then, the install
  guide should say to bind DICOM, HL7 and the dashboard to the LAN address.

## What the clinic receives

1. The network set up and tested, with the firewall rules above.
2. The key register and its audit trail, on request.
3. Alerts when a link goes quiet.
4. Monthly key rotation, with no visits needed.
5. Same-day removal of a lost device or a person who left.

NOM-024-SSA3 asks for access control and traceability of health information.
Items 2–5 are meant to support that. Have someone check which articles they
cover before we cite the standard in a sale.

## How we describe it

- Say: "a WireGuard network with a 256-bit pre-shared key, which current
  knowledge says resists quantum attacks, set up and run by Carino Support".
- Don't say "quantum-proof", "unbreakable" or "Carino encryption".

## What has to be built

| Where | What |
|---|---|
| carino-support | the Site network part: `carino-site` on Linux, Windows and macOS; hub firewall rules; approval of new members; Remove now; handshake reports; switching keys at a set time |
| licence service (carino/beelink) | site networks on the console; PSKs per link with rotation and switch times; the key register's new dates; alerts for quiet links |
| Carino-DICOM | install guide: binding to the LAN address, and how the clinic network fits with DICOM-TLS |

## Open questions

- Does the hub have to be the Carino DICOM box, or can it be the clinic's
  router or another machine?
- How do members find the hub when the clinic has no fixed address? It must be
  self-hosted dynamic DNS, never a hosted relay.
- Monthly rotation: right period? Which part of the support contract pays for
  the offline mode's visits?
