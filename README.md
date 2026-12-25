<p align="center">
  <a href="https://my.home-assistant.io/redirect/hacs_repository/?owner=tiehfood&repository=ha-miele-at-lan&category=integration">
    <img alt="Open in HACS" src="https://my.home-assistant.io/badges/hacs_repository.svg"/>
  </a>
</p>
<p align="center">
  <a href="https://github.com/tiehfood/ha-miele-at-lan/releases/latest">
    <img alt="Latest release" src="https://img.shields.io/github/v/release/tiehfood/ha-miele-at-lan?label=release"/>
  </a>
  <a href="https://www.home-assistant.io">
    <img alt="HA 2024.12+" src="https://img.shields.io/badge/HA-2024.12%2B-blue.svg"/>
  </a>
  <a href="LICENSE">
    <img alt="License" src="https://img.shields.io/github/license/tiehfood/ha-miele-at-lan.svg"/>
  </a>
  <a href="https://www.buymeacoffee.com/tiehfood">
    <img alt="Buy Me A Coffee" src="https://raw.githubusercontent.com/pachadotdev/buymeacoffee-badges/main/bmc-orange.svg"/>
  </a>
</p>

# Miele@LAN

Miele@LAN brings your Miele@home appliances into Home Assistant over your home network.
Home Assistant talks to each appliance directly. There is no cloud service in between and no extra server to run.
The Miele app keeps working alongside it.

<!-- ha-marketplace:exclude-start -->
**Contents:**
[What you get](#what-you-get) ·
[Supported appliances](#supported-appliances) ·
[Before you start](#before-you-start) ·
[Installation](#installation) ·
[Set up](#set-up) ·
[Using it](#using-it) ·
[Good to know](#good-to-know) ·
[Troubleshooting & FAQ](#troubleshooting--faq) ·
[Getting help](#getting-help)
<!-- ha-marketplace:exclude-end -->

## What you get

- **Local control.** Your appliances keep working in Home Assistant when the internet is down or Miele's cloud is slow.
- **Fast updates.** Appliances send changes to Home Assistant the moment they happen. Where that is not possible, Home Assistant asks for updates on a timer.
- **All appliances in one go.** One setup adds every appliance in your Miele household.
- **Useful sensors.** Programme, phase, time remaining, finish time, progress, temperatures, doors, and more.
- **Controls where the appliance allows them.** Start, stop, pause, power, light, hood fan and programme choice for dishwashers, washing machines, washer-dryers and dryers.
- **Energy and water data** on some dishwashers and washing machines, ready for the Energy dashboard.
- **English and German** user interface.

## Supported appliances

Each appliance shows up as its own device in Home Assistant.
What you get depends on the appliance type, and sometimes on the model and its firmware (the software inside the appliance).

| Appliance | What you can see | What you can control |
|---|---|---|
| **Oven** (including steam, combi and microwave ovens) | Status, programme, phase, time remaining, time elapsed, start time, progress, finish time, cavity and core temperature, target temperatures, door, notifications | Stop program, Target temperature, Power, Light, Wake |
| **Hob** | Status, per cooking zone: power level, residual heat, timer, pot detected. Cooktop timer | — (view only) ¹ |
| **Dishwasher** | Status, programme, phase, times, progress, finish time, door, notifications. On some models: AutoDos PowerDisk, salt and rinse aid levels, what a notification says, energy and water use ². Older models: the options chosen for the programme ⁷ | Start, Stop (remote), Pause, Resume, Power, Wake, Programme ³ |
| **Washing machine, tumble dryer, washer-dryer** | Status, programme, phase, times, progress, finish time, door, notifications, target temperature, spin speed, drying step, Smart grid. On some models: TwinDos fill levels and dosage, energy and water use ² | Start, Stop (remote), Power, Wake, Programme ³ ⁴. Tumble dryers: Drying step, DryCare 40 ³ |
| **Fridge, freezer, fridge-freezer** | Temperature and target temperature per zone, door per zone, SuperCool, SuperFreeze | — (view only) ⁵ |
| **Wine cabinet** | Temperature and target temperature per zone, door per zone | — (view only) ⁵ |
| **Hood** | Status, fan level, filter use ⁶ | Ventilation fan, Fan run-on time and Light, **or** Power and Light ⁶ |
| **Coffee system** | Status, Running, Notification, Mobile Start. CM6 machines: programme (the drink), phase, programme type, whether it needs attention, drinks until descaling and until brew unit degreasing, the latte macchiato count and hours of operation. CM7 machines: programme (the drink), phase, the message the machine waits on, drinks until descaling and until brew unit degreasing, and the descaling cartridge | Power, Light, Wake |
| **Dish warmer** | Status, door | Power |

Semi-professional appliances, such as the PG8133 dishwasher, are found too. They announce themselves under their own network name (`_mielesemiprof._tcp`), and Miele@LAN looks for both. The PG8133 has no DOP2, so it gets status, programme, phase, times and door, and per-programme energy and water if its firmware shares them (not yet confirmed on a PG8133), but no programme list.

**Wake** and **Stop (remote)** are explained under [Using it](#using-it). **Smart grid** shows whether the machine's SmartGrid setting is on.

Every appliance also gets a **Failure** sensor and a few **diagnostic** sensors (Wi-Fi signal, push status, remote control setting, and more).
Some diagnostic sensors are turned off by default. To turn one on, open the device page, show the hidden entities, select the sensor, open its settings and switch on **Enabled**.

**Notes**

1. The KMDA7634 and KMDA7876 hobs also show **Extractor speed** (Off, 1–3, Boost). It is read-only: the extractor cannot be changed from Home Assistant, nor from the Miele app.
2. These values only exist where the appliance's firmware shares them. They show up on their own after setup, as soon as the appliance first answers, so they can take a while to appear. Lifetime energy and water totals have been seen on G7655, G7197 and G7650 dishwashers and on WEJ885 and WCI660 washing machines; a lifetime energy total on the TEL785WP tumble dryer. Energy and water use for the current or last programme exist for older washing machines (checked on a WMV960) and older dishwashers (checked on a G6992), both on the old protocol. Newer appliances that share these counters get them too (seen counting during a programme on a WCI660 washing machine).
3. The **Programme** list appears only on dishwashers, washing machines, washer-dryers and dryers that share their programme list (for example a G7655 dishwasher or a TWH780WP dryer). Tumble dryers that share their programme options (for example a TWH780WP) also get **Drying step** and **DryCare 40**. Tumble dryers with an EK037 network module get none of these. See [Choosing a programme](#choosing-a-programme).
4. Washing machines, washer-dryers and dryers get **Power** once they have answered the DOP2 device read, so the first time it can take until the appliance is next switched on. After that they keep it across restarts. Those without DOP2 (the older protocol, and the newer W2/T2 machines) get no Power switch. Power has been confirmed on a WTR870 washer-dryer; other models get the same command, but it has not been checked on them yet.
5. Miele does not allow changing settings on fridges, freezers and wine cabinets over the home network. You can watch them, but not change temperatures or switch SuperCool or SuperFreeze. Changes you make in the Miele app still show up in Home Assistant right away. Wine cabinets that report their interior light also get a **Light** entity. Whether switching it works has not been confirmed yet.
6. Hoods come in two kinds, depending on the hood's protocol. One kind gets a **Ventilation** fan (off, Level 1–3, Boost, and Boost 2 on hoods with a second booster level), a **Fan run-on time** setting (Off, 5 or 15 minutes) and **Grease filter** and **Charcoal filter** sensors. They show in % how much of the hood's own operating-hour limit each filter has used, and can go above 100 % when a filter is overdue. The 0–4 saturation grades (**Grease filter saturation**, **Charcoal filter saturation**) appear only on hoods that report them. Its **Light** can be dimmed if the hood reports a dimmable light. The other kind gets a **Power** switch and a read-only **Ventilation step** sensor. **Fan run-on time** shows the last value set from Home Assistant; the hood does not report it.
7. Dishwashers on the old protocol (for example a G6840) get read-only sensors for the options chosen for the programme, named as in the Miele app: **Extra short**, **Extra economical**, **Extra dry**, **Intensive lower basket**, **Soak**, **Pre-wash** and **Additional drying**. Only options the dishwasher has offered appear, so a sensor can show up the first time its option is offered on the panel. The panel may call Extra short **Turbo** and Extra economical **Eco**. The sensors follow the panel within one update, up to about a minute, so right after Start they can show the previous choice until the dishwasher is read again. They keep their values while the programme runs and after it ends, and turn off once the dishwasher is switched off. The options cannot be changed from Home Assistant.

## Before you start

Check these points first. Most setup problems come from one of them.

- [ ] **Home Assistant 2024.12 or newer.**
- [ ] **Your appliances are connected to your Wi-Fi** and work in the Miele app.
  If an appliance has never been connected, set it up in the Miele app first. That is the easiest way.
- [ ] **Home Assistant and the appliances are on the same network.**
  Appliances announce themselves on the local network (this is called mDNS or "multicast"). Home Assistant must be able to hear those announcements.
  Separate networks for smart devices (VLANs), some mesh Wi-Fi systems and Docker setups can block them. See [Appliance not found](#appliance-not-found-or-setup-fails) under Troubleshooting if this applies to you.
- [ ] **Remote control is allowed on the appliance.**
  Controls only work when the appliance allows them. On the appliance's own settings menu, switch on **Remote control** (also called **Mobile controllable**). To start washing machines and dryers from Home Assistant, also switch on **Mobile Start** on the appliance.
- [ ] **You know how you will get your household key.**
  Every Miele household has a secret key. Home Assistant needs it to talk to your appliances. You have three options:
  - **Log in with your Miele account (recommended).** Home Assistant fetches the key from Miele for you. You need a desktop computer with Chrome, Edge or Firefox for one step.
  - **Paste tokens** you already have from an earlier Miele login. For advanced users.
  - **Paste the GroupID and GroupKey** if you already have them. Nothing is sent to Miele.

<!-- ha-marketplace:exclude-start -->
## Installation

### Home Assistant 2026.11 and newer (Marketplace)

The Marketplace replaced HACS in Home Assistant 2026.11. Miele@LAN is in its catalog.

**One click:** select this button, then confirm in your Home Assistant.

[![Open Marketplace repository on My Home Assistant](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=tiehfood&repository=ha-miele-at-lan&category=integration)

**Or by hand:**

1. In Home Assistant, go to **Settings** > **Marketplace**.
   The first time, you see a notice called "Before you install from the Marketplace". Read it, tick **I understand the risks and agree**, and select **Continue**.
2. Search for **Miele@LAN** and select it.
3. Select **Install**. Check the version in the dialog and select **Install** again.
4. On a first install, setup usually opens on its own and asks you to pick a setup method. Go on with [Step 2](#step-2-choose-how-to-get-your-household-key) under Set up.
   If Home Assistant says it needs a restart first, select **Restart Home Assistant**. Afterwards, open Miele@LAN in the Marketplace again and select **Set up**.
   If you close setup, you can start it later under **Settings** > **Devices & services**.

If you used HACS before upgrading to 2026.11, your Miele@LAN install moved to the Marketplace automatically. You do not need to do anything.

### Home Assistant 2026.10 and older (HACS)

1. Open **HACS** in the sidebar.
2. Search for **Miele@LAN** and select it.
3. Select **Download**.
4. Restart Home Assistant.
5. After the restart, go on with [Set up](#set-up).

### Manual installation

1. Download **Source code (zip)** of the latest release from the [releases page](https://github.com/tiehfood/ha-miele-at-lan/releases/latest).
2. Unzip it and copy the folder `custom_components/miele_lan/` into your Home Assistant configuration folder (the folder that holds `configuration.yaml`).
   The result must be `custom_components/miele_lan/` next to `configuration.yaml`.
3. Restart Home Assistant.
4. After the restart, go on with [Set up](#set-up).
<!-- ha-marketplace:exclude-end -->

## Set up

### Step 1: Add the integration

[![Start setup of Miele@LAN on My Home Assistant](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=miele_lan)

Or by hand:

1. Go to **Settings** > **Devices & services**.
2. Select **Add integration** and search for **Miele@LAN**.
3. Home Assistant asks you to **pick a setup method**. Go on with Step 2.

You only do this once. One setup covers every appliance in your Miele household.

### Step 2: Choose how to get your household key

Most people choose Option A.

#### Option A: Cloud pairing (recommended)

This option uses your Miele account once, to fetch your household key. All control and updates then stay on your home network.
Do this step on a **desktop computer with Chrome or Edge** (Firefox works too).

1. Choose **Cloud pairing (recommended — uses your Miele account, doesn't break the Miele app)**.
2. Pick the **Country** your Miele account is registered in, and select **Submit**.
   This is the country you chose when you created the account. It is not always the country you live in now. [My country is not in the list](#my-country-is-not-in-the-list) under Troubleshooting lists the choices.
3. Home Assistant shows a link called **Open the authorization URL**. Before you open it:
   1. Open the browser's developer tools: **F12** on Windows and Linux, **Cmd+Option+I** on a Mac.
   2. Select the **Network** tab.
   3. Make sure the list is not cleared when the page changes. Chrome and Edge: tick **Preserve log**. Firefox: open the gear icon in the Network tab and tick **Persist Logs**.
4. Open the link and log in with your Miele account.
5. At the end, the browser refuses to open a link that starts with `miele://`. **That is expected.**
6. In the **Network** tab, find the **last entry whose address starts with `miele://`**. It is usually shown in red as blocked.
   To find it faster, type `oauth2-code` into the filter box of the Network tab.
7. Right-click that entry and copy its address. Chrome and Edge: **Copy** > **Copy URL** (**Copy link address** in some versions). Firefox: **Copy Value** > **Copy URL**.
8. Go back to Home Assistant. Paste the whole `miele://oauth2-code/?code=…&state=…` address into the field and select **Submit**.

**If it fails:**

- "The pasted URL is not a valid `miele://oauth2-code/...` redirect": you copied the wrong entry, or one from an earlier attempt. Copy the last `miele://` entry from this attempt.
- "Cloud login failed": the code was already used or has expired. Start setup again and paste the address right after logging in.
- "Could not fetch your household GroupKey from Miele cloud": check that you picked the right country and that your account has appliances in the Miele app. Otherwise use Option C.

**What happens next:** Home Assistant fetches your household key, finds your appliances on the network and adds them.
After a short moment you see each appliance as a device under **Settings** > **Devices & services** > **Miele@LAN**.
Home Assistant does not keep your Miele login.

#### Option B: Paste pre-obtained tokens

For advanced users who already have a Miele **access token** from an earlier Miele login (for example from another Home Assistant install).

1. Choose **Cloud pairing — paste pre-obtained tokens**.
2. Pick your **Country**, paste the **Access token**, and select **Submit**.

What happens next is the same as in Option A.

#### Option C: Paste GroupID + GroupKey

Use this if you already have your household's **GroupID** (16 hexadecimal characters) and **GroupKey** (128 hexadecimal characters). Nothing is sent to Miele, so it works no matter which country your account is in.

1. Choose **Paste GroupID + GroupKey (for households whose key you already have)**.
2. Paste the **GroupID** and the **GroupKey**, and select **Submit**.

**What happens next:** Home Assistant looks for appliances on your network that belong to this household and adds them.
This option needs the appliance announcements (mDNS) to reach Home Assistant during setup. If none arrive, you see "No appliance of this household found. Check the GroupID and GroupKey, and that Home Assistant is on the same network as the appliances." See [Appliance not found](#appliance-not-found-or-setup-fails) under Troubleshooting.

### After setup

- **Values and entities fill in over time.** Many sensors show "Unknown" until the appliance is switched on. Consumable levels, energy totals, the programme list and the dishwasher's **Active notification** are added once the appliance first answers. See [A sensor stays "Unknown" or empty](#a-sensor-stays-unknown-or-empty) under Troubleshooting.
- **Added a new appliance to your household later?** Go to **Settings** > **Devices & services** > **Miele@LAN**, select the three dots and choose **Reload**. The new appliance is picked up.
- **Something missing?** See [One appliance is missing](#one-appliance-is-missing-the-others-work) under Troubleshooting.

### Optional: Configure

Most people never need this. Go to **Settings** > **Devices & services** > **Miele@LAN** and select **Configure**.

- **Static IP addresses.** Only needed if your network blocks appliance announcements. Give the appliance a fixed address in your router first, or it may change. Then enter that IPv4 address in the field labelled with the appliance's fab number (its serial number); the form lists each appliance's name next to its number. Leave a field empty to keep automatic discovery.
  An appliance that is not listed goes in the **Other appliances** box below the fields, one line per appliance as `fabnumber=IP address`. The fab number has 12 digits. Home Assistant sets such an appliance up at that address. Remove its line when the appliance is gone, or Home Assistant keeps looking for it.
  If no appliances are listed yet, the form shows only one text box, filled in the same way.
- **Advertise address.** The IPv4 address appliances should use to reach Home Assistant. Only needed if Home Assistant runs behind a reverse proxy or in an isolated network. Leave it empty to detect it automatically. Never enter an appliance's address here.
- **Push updates.** On by default: appliances send changes to Home Assistant the moment they happen. Leave it on unless another program on the Home Assistant host already uses port 18082 (then reload Miele@LAN after saving, see [Miele@LAN shows "Failed to set up"](#mielelan-shows-failed-to-set-up)), or you are troubleshooting an appliance problem and want to rule push updates out. Home Assistant then registers nothing on the appliances, or removes its registration, and asks each one for its state itself: once a minute, and every 10 seconds while a programme runs. The setting applies to all appliances.

Saving reloads the integration.

## Using it

### Start, stop and pause

Use the buttons on the appliance's device page.

- **Dishwasher:** **Start**, **Stop (remote)**, **Pause** and **Resume**.
- **Washing machine and dryer:** **Start** and **Stop (remote)**.
  Start works when the machine is **Waiting to start**, or when it is **Programmed** and **Mobile Start** is switched on at the machine.
  On older washing machines and dryers a delay set at the machine is kept and Start arms it, as in the Miele app.
  Stop works while a programme is waiting to start or running.
- **Oven:** **Stop program**, and **Target temperature** to change the temperature of the selected or running programme.
  It is available while the oven has a programme selected. Each programme has its own temperature range; the oven refuses a value outside it and keeps the old one.
- **Power:** ovens, dishwashers, washing machines, dryers, coffee systems, dish warmers and some hoods have a **Power** switch.
  If the appliance is in deep standby, Home Assistant wakes it and tries again. A switch can then take a few seconds.
  Older dish warmers and coffee systems are switched the way the Miele app does it, without this wake-and-retry.
- **Wake:** wakes the appliance from deep standby so it accepts commands. On washing machines and dryers this also switches the display on.

Appliances without the **Programme** selector below take their programme from the appliance itself or the Miele app.

### Choosing a programme

Dishwashers, washing machines, washer-dryers and dryers that share their programme list get a **Programme** selector.

1. Switch the appliance on. On a washing machine or dryer, also choose **Mobile Start** and press **Start** on the machine first: a dryer refused the programme until Mobile Start was active.
2. Pick a programme in the **Programme** selector.
3. Press **Start** when you are ready. Choosing a programme never starts it.

You can only choose a programme while the appliance is on and not running. A washing machine or dryer is never woken to read its programme list, so the selector appears up to about 10 minutes after the machine is first switched on while Home Assistant runs. Tumble dryers with an EK037 network module, or one Home Assistant cannot identify, do not get the selector: reading the programme selection knocked one such dryer off the network. The device page shows the module under **Hardware**.

On tumble dryers, once a programme is chosen you can also set:

- **Drying step**: only the steps the chosen programme allows, driest first. It shows the step the dryer uses: with DryCare 40 on, a dryer switched Extra dry to Normal.
- **DryCare 40**: available only for programmes that offer it.

Both follow a programme chosen on the machine, in the Miele app or in Home Assistant. A drying step or DryCare 40 change made at the machine can take up to 10 minutes to show, unless the programme or the drying step changes with it. Tumble dryers with an EK037 network module do not get these controls.

### Energy dashboard

Some appliances report how much energy and water they use:

- **Lifetime energy consumption** and **Lifetime water consumption**: dishwashers and washing machines that share this data (seen on G7655, G7197 and G7650 dishwashers and on WEJ885 and WCI660 washing machines). Tumble dryers that share it get the energy total only (seen on a TEL785WP). A washing machine or dryer is not woken to read them, so they update while it is on. In between they keep their last value, also across a Home Assistant restart.
- **Energy consumption** and **Water consumption** for the current or last programme: older washing machines and dishwashers on the old protocol (checked on a WMV960 and a G6992), and newer appliances that share these counters. On newer appliances they appear once the appliance first reports a programme's consumption, and keep their last value across a Home Assistant restart. Counting during a programme has been seen on a WCI660 washing machine; on dishwashers it has not been checked yet. A washing machine or dryer is read about every 10 minutes and never woken, so the value can be up to 10 minutes behind. The value stays after the programme ends. The WCI660 resets it to 0 when switched off, but Home Assistant only sees that if it reads the machine before it goes to sleep, so usually the last programme stays until the machine is next switched on. Tumble dryers of the older generation do not report their per-programme energy use.
- **Last programme energy consumption** and **Last programme water consumption**: the completed programme's totals on newer appliances that share them (seen on WEJ885 and WCI660 washing machines, and energy on a TEL785WP tumble dryer). They appear once the appliance first reports a completed programme and keep that value while it sleeps and across a Home Assistant restart. While a programme runs they still show the one before; they change when it ends, on washing machines and dryers within about 10 minutes. Laundry is never woken for them.

For the Energy dashboard, go to **Settings** > **Dashboards** > **Energy**. Use the lifetime sensors where they exist, or the per-programme sensors on older appliances without lifetime totals. Add the energy sensor under **Individual devices** and the water sensor under **Water consumption**. Do not add both lifetime and per-programme sensors for the same appliance, or its consumption will be counted twice. The current- and last-programme sensors on newer appliances provide a per-cycle view and are not meant for the Energy dashboard.

For a tumble dryer that reports no energy use, use a smart plug that measures power instead.

- **Energy forecast** and **Water forecast**: the appliance's forecast for the selected programme, in %. The Miele app shows 100 % as five drops. Seen on a WCI660 washing machine (energy and water) and on G7655, G7197 and G7650 dishwashers (energy only). They appear once the appliance first reports a forecast. After a Home Assistant restart they keep their last value until the appliance is read again. A washing machine or dryer is read about every 10 minutes and never woken, so a new selection can take up to 10 minutes to show. A dishwasher's value updates only while it is on. The value stays after the programme ends. They are not meant for the Energy dashboard.

### Notifications and automations

Useful entities for automations:

- **Status**, for example **Program ended**, to get a message when the laundry is done.
- **Running**, which is on while a programme runs.
- **Finish time** and **Remaining**, for "ready at" messages.
- **Door**, for example to remind you to unload the dishwasher.
- **Failure** and **Notification**, which turn on when the appliance reports a problem or a message.
- **Extra short**, **Extra economical** and the other option sensors on dishwashers on the old protocol, for example for a "started with Turbo" message. They are read-only and appear only for options the dishwasher has offered; see note 7 under [Supported appliances](#supported-appliances).
- **Active notification**, on dishwashers that share it (seen on G7310, G7650 and G7655): what the notification says, for example **Add salt**, **Add rinse aid** or **PowerDisk empty**. Its attributes list every active notification. The **Notification** event fires once for each new one, so an automation does not have to compare states. Both follow the dishwasher within about a minute while it is switched on, and the dishwasher is never woken for them.
- **Active notification** on CM7 coffee machines (seen on a CM7750): the message the machine waits on at the panel, for example **Check level in water container, bean container and waste container** or **Empty the drip tray and the waste container**, with the **Notification** event as on dishwashers. Both are there from setup and show **None** until a message comes up. The message is read only while the machine shows one: with push updates as soon as the machine reports that it shows a message, otherwise within about a minute. The name is usually what the Miele app means by the message, which is not always the exact text on the panel; for 25025, where the two differ, it follows the panel. The attributes list the raw ids, and questions the machine asks (for example **Water container empty. Continue?**) also under `query_ids`. Nothing here answers or dismisses a message.
- **Needs attention** on CM6 coffee machines: on while the machine asks for something at its panel. Seen on a CM6160 that asked to empty the drip tray and the waste container, while **Notification** and **Failure** stayed off.
- **Program ID**, **Program phase** and **Program type** on CM6 coffee machines (seen on a CM6160 making a cappuccino and a latte macchiato): the drink and phase names are the ones Home Assistant's official Miele integration uses, and an unnamed code shows as its number. A CM6160 reports no remaining time.
- **Cappuccino count**, **Latte macchiato count**, **All coffees count** and the other drink counts, **Drinks until descaling**, **Drinks until brew unit degreasing** and **Hours of operation** on CM6 coffee machines (seen on a CM6160): diagnostic sensors with the counts the machine keeps itself. A drink gets its sensor once the machine has made one. The machine shares the counts only while it is on, so they are read each time it is switched on and after each drink, and they keep their last value while it is off. 51 drinks until descaling most likely means more than 50, as the machine's display shows it.
- **Drinks until descaling**, **Drinks until brew unit degreasing** and **Descaling cartridge** on CM7 coffee machines (seen on a CM7750): diagnostic sensors with the raw drink counts and the state of the descaling cartridge, read every 10 minutes, also in standby, and the machine is never woken for them. The Miele app shows a count above 50 as **Automatically** (descaling with the descaling cartridge in) or **not needed**.

Create automations as usual under **Settings** > **Automations & scenes**.

## Good to know

- **How fast updates arrive.** Most appliances send changes to Home Assistant straight away. Appliances that cannot do that are checked every 10 seconds while a programme runs and every 60 seconds otherwise.
- **Washing machines and dryers are never woken** by Home Assistant's background checks.
  To read consumable levels, Home Assistant wakes a dishwasher's network module at most once after it starts or Miele@LAN is reloaded. If your dishwasher switches itself on, please [open an issue](https://github.com/tiehfood/ha-miele-at-lan/issues).
- **One household per Home Assistant.** Miele@LAN supports one Miele household per Home Assistant install.
- **One Home Assistant per household.** If two Home Assistant installs run Miele@LAN on the same appliances, each one removes the other's registration from the appliances when it starts. The other install then loses its instant updates and falls back to checking on a timer.
- **No firmware updates.** Miele@LAN does not update the appliance's firmware.
- **Moving from the official Miele integration?** Entity names are different, so check your automations and dashboards after the switch.
- **Removing Miele@LAN** tries to remove Home Assistant's registration from every appliance it has reached since Home Assistant started. An appliance that is switched off or out of reach at that moment keeps the registration. Leftover registrations are cleared automatically the next time Miele@LAN is set up.

## Troubleshooting & FAQ

### Appliance not found or setup fails

You see "no Miele devices reachable on the LAN yet", or the integration shows **Retrying setup**.
That means Home Assistant does not hear the appliances' announcements (mDNS). Home Assistant keeps retrying on its own.

Check:

1. **Same network.** Home Assistant and the appliances must be on the same network segment.
   - Separate VLANs or guest networks block the announcements. If you use them, ask your router to forward mDNS between them (an "mDNS reflector" or "mDNS repeater").
   - Some managed switches (IGMP snooping), access points and mesh systems filter the announcements.
   - In Docker, run Home Assistant with host networking (`network_mode: host`).
2. **Look at what Home Assistant hears.** Go to **Settings** > **System** > **Network** and open the Zeroconf browser. Search for `_mieleathome._tcp`. Semi-professional appliances, such as the PG8133 dishwasher, are listed under `_mielesemiprof._tcp` instead.
   An entry starting with "HomeAssistant" is Miele@LAN itself, not an appliance.
   If that is the only entry, the appliance announcements do not reach Home Assistant: fix the network (point 1) or use static IP addresses. If your appliances are listed, reload the integration.
3. **Restart the appliance's network module.** Some appliances only start announcing themselves after they are unplugged and plugged back in.
4. **Weak Wi-Fi.** An appliance with a weak signal can miss the short search. Reload the integration to try again.

If you cannot fix the network, enter static IP addresses under [Configure](#optional-configure). Updates may then come in by polling only, not instantly.

### One appliance is missing, the others work

1. Look under **Settings** > **System** > **Repairs** for "… could not be set up" or "Miele@LAN can't reach …". Each appliance gets its own entry, which names the appliance and gives the reason.
2. **"no LAN IP found"**: Home Assistant cannot find the appliance on the network. See [Appliance not found](#appliance-not-found-or-setup-fails), or enter its IP address under [Configure](#optional-configure).
3. **"signed verify failed"**: the appliance is offline, or it is in a different household.
4. **"its clock is … ahead of Home Assistant's"**: some appliances refuse a request whose time is more than a few minutes behind their internal clock, even when their display shows the right time. Only a clock that runs ahead matters. When an appliance refuses a request this way, Miele@LAN sends it again with the appliance's own time, and this message appears only when that did not help either. Switch the appliance off at the mains (fuse or plug) for a minute and give it a few minutes afterwards. It is then set up on its own. If every appliance reports this, check the clock of the Home Assistant machine.
5. **The log says "this LAN has Miele appliance(s) in household …, which is not this entry's household …"**: an appliance on your network is in a different Miele household. If it is yours, see the next question. It can also be a neighbour's appliance.

An appliance that is already set up gets no Repairs entry when Home Assistant cannot reach it. Its entities show as unavailable, and it comes back on its own once it answers.

If the missing appliance is your only one, there is no Repairs entry. Check the log instead (see [Getting help](#getting-help)).

### Miele@LAN shows "Failed to set up"

Check the log (see [Getting help](#getting-help)).

**"household … has no appliances, but this LAN has Miele appliance(s) in household …"**: your appliances belong to a different Miele household than the one your account holds now. This can happen after reinstalling the Miele app or pairing again. Fix it in one of two ways:

- Pair the appliances again in the Miele app, so they join your current household. Then reload Miele@LAN.
- Or use **Paste GroupID + GroupKey** (the log calls it "Paste household credentials") with the key of the household the appliances belong to.

**"household … has no appliances yet — … no Miele appliance answered mDNS on this LAN"**: no appliance answered when Miele@LAN started. Home Assistant tries again by itself, so this can be harmless right after a restart, while the appliances or the network are still starting. If it keeps coming back, it is a network problem. See [Appliance not found](#appliance-not-found-or-setup-fails).

**"could not bind push listener on port 18082"**: another program on the Home Assistant host already uses port 18082. Free the port, or switch off **Push updates** under [Configure](#optional-configure). Then reload Miele@LAN.

### My country is not in the list

Pick the country your Miele **account** is registered in. 66 countries are supported:

```
ae ar at au be bg br ca ch cl cn co cy cz de dk ee eg es fi fr gb ge gr gt hk hr hu
id ie il in is it jp kr kw lb lt lu lv md mt mx my ng nl no nz pa ph pl pt qa ro rs
sa se sg si sk th tr ua us za
```

If yours is missing, use **Paste GroupID + GroupKey**. It does not depend on the country.

### A button or switch does not work

**Start, Stop (remote), Pause and Resume:**

- **"Remote control is off on this appliance"**: switch on **Remote control** in the appliance's settings menu. The **Remote control** sensor shows the current setting.
- **"Start is not available right now"** on a washing machine or dryer: Start works when the machine shows **Waiting to start**, or when a programme is set and **Mobile Start** is on. Switch on Mobile Start on the machine; the **Mobile start** sensor turns on when it is active. If no programme is chosen yet, choose one on the machine first.
- **"Stop is not available right now"**: Stop only works while a programme is waiting to start or running.
- **"The appliance refused this command (HTTP …)"**: the appliance did not accept the command in its current state. Check the points above.

**Power, Stop program, Target temperature and Programme:**

- **"Remote control was refused"**: switch on **Remote control** / **Mobile controllable** in the appliance's settings menu.
- **"This appliance's firmware does not accept remote commands over the local API"**: some firmware blocks the Power switch and the programme choice over the home network. There is nothing to fix in Home Assistant. Start, Stop, Wake and Light can still work on these appliances.
- **"The appliance rejected the temperature"**: the selected programme does not allow this temperature. Choose one inside the range the oven offers for that programme.
- **"Mobile Start is not active on the appliance"** when choosing a programme on a washing machine or dryer: choose Mobile Start and press Start on the machine, then choose the programme again.
- **"The appliance rejected the command (HTTP 500)"**: the appliance cannot carry out this command right now, or this model does not support it over the home network.

### The Power switch takes a few seconds

If the appliance is in deep standby, switching it on wakes it and keeps trying again for about 45 seconds, in rare cases a little over a minute. One press is enough.

### A sensor stays "Unknown" or empty

- **Remaining, Elapsed, Start in and the programme:** these are hidden while the appliance is off, switched on without a programme, or idle. They show while a programme is set, running, paused or just finished. This matches the Miele app.
- **Right after setup:** many values only appear once the appliance is switched on.
- **Consumables, energy totals, programme list:** these appear after the appliance first answers. Switch the appliance on and wait up to about 10 minutes. If they still do not appear, reload Miele@LAN while the appliance is on.
- **Still "Unknown" while the appliance is running?** That is not expected. Please [open an issue](https://github.com/tiehfood/ha-miele-at-lan/issues) with your model.

### What does "Push status" mean?

**Push status** is a diagnostic sensor on each appliance. It shows how the appliance sends updates:

| Value | Meaning |
|---|---|
| **Push active** | Push works. The appliance has sent updates. |
| **Push ready, no update yet** | Push is set up. No update has arrived yet. |
| **Basic push, no update yet** | The appliance supports only the basic way of sending updates. This is normal for some models. No update has arrived yet. |
| **Polling only** | No push. Home Assistant asks the appliance on a timer. |

If push never arrives, the appliances may not be able to reach Home Assistant. They connect on **TCP port 18082**, so a firewall on the Home Assistant host must let incoming connections on that port through. Behind a reverse proxy or in an isolated network, set the **Advertise address** under [Configure](#optional-configure) and forward port 18082 to Home Assistant.

### How do I update Miele@LAN?

Updates show up like any other Home Assistant update. Install the update, then restart Home Assistant when asked.

### Will the Miele app keep working?

Yes. You can use the Miele app and Miele@LAN at the same time.

## Getting help

Open an issue on [GitHub](https://github.com/tiehfood/ha-miele-at-lan/issues). Please include your appliance model and your Home Assistant version.

**Before you post anything, remove** serial numbers (fab numbers), IP addresses, Wi-Fi network names, GroupIDs and GroupKeys. Never post your GroupKey: anyone who has it can control your appliances.

### Debug logs

The easiest way:

1. Go to **Settings** > **Devices & services** > **Miele@LAN**.
2. Select the three dots and choose **Enable debug logging**.
3. Do the thing that does not work.
4. Select the three dots again and choose **Disable debug logging**. Home Assistant downloads the log file.

Or add this to `configuration.yaml` and restart:

```yaml
logger:
  logs:
    custom_components.miele_lan: debug
```

With debug logging on, each appliance's state appears in the log as lines containing `polled /State:` or `push /State content:`. These lines help the most.
Network captures do not help, because the traffic is encrypted.

### Read raw data from an appliance

The maintainer may ask you for raw data. Go to **Developer tools** > **Actions** and use one of these. Both only read; they never change anything on the appliance.

- `miele_lan.dump_rest_resource` (**Dump REST resource**): pick the device and a resource (`Ident`, `State`, `State.ExtendedState`, or `Index` for the list of resources the appliance offers). A name from that list can be typed in too, for example `Settings/`.
- `miele_lan.dump_dop2_leaf` (**Dump DOP2 leaf**): pick the device and enter the unit and attribute numbers you were asked for.

In their result, both replace the serial numbers of the household's appliances, and every `FabNumber` value, with `X` characters.

There is also an experimental `miele_lan.select_program` action (**Select programme (experimental)**). It **does** change the selected programme on the appliance. Only use it when asked in an issue.

## For developers

The integration lives in `custom_components/miele_lan/`. The tests are in `tests/`.

```sh
git clone https://github.com/tiehfood/ha-miele-at-lan
cd ha-miele-at-lan
python3 -m venv virtenv && . virtenv/bin/activate
pip install homeassistant pytest pytest-asyncio pyyaml
python -m pytest tests/
```

`tools/` contains two helpers that run from a repository checkout with the packages above installed:

- `tools/miele_lan_provision.py` sets up a factory-fresh appliance without the Miele app. It has the subcommands `wifi`, `commission`, `pair` and `verify`; run it with `--help` for the options. The keys are saved to `keys.yaml` in the repository root, which git ignores; pass `--out` (or `--keys` for `verify`) to use another file.
- `tools/dump_map_countries.py --check` compares the supported country list with Miele's service.

> **Warning:** the appliance does not check commissioning data. If it receives an empty or wrong key, it can lock itself to that key, and the real key is then refused. The only way back is on the appliance: settings menu > **Miele@home** > reset, then reconnect it in the Miele app. Use `tools/miele_lan_provision.py`, which checks the keys before sending. Do not send keys by hand with `curl` or a script.

## Disclaimer

This project is independent and not affiliated with, endorsed by, or supported by Miele & Cie. KG. **Miele®** and **Miele@home®** are registered trademarks of Miele & Cie. KG; the appliance model names used here (such as KMDA, G and WMV) are likewise Miele trademarks used here purely for identification. Use of this software may void your appliance warranty — use at your own risk.

The brand icons at `custom_components/miele_lan/brand/` are the property of Miele & Cie. KG and are bundled here so Home Assistant can render the manufacturer logo on the device card. If a Miele representative would like them removed or replaced, please open an issue.

## Credits

Built on years of prior reverse-engineering. Thanks to:

- **[akappner](https://github.com/akappner)** — [`MieleRESTServer`](https://github.com/akappner/MieleRESTServer), [`asyncmiele`](https://pypi.org/project/asyncmiele/), and [`dop2rs`](https://github.com/akappner/dop2rs). Original public RE of `MieleH256`, DOP2, and the provisioning flow.
- **[schneidair](https://community.home-assistant.io/u/schneidair)** — independent discovery of the `MielePairing:Pairing` auth on EK057S.
- **[ajander](https://community.home-assistant.io/u/ajander)** — SpeedOven commissioning pcap.
- **[astrandb](https://github.com/astrandb)** + the HA core Miele maintainers — upstream cloud integration and [`pymiele`](https://pypi.org/project/pymiele/), used here for cross-reference.
- **HA Community thread [#840093](https://community.home-assistant.io/t/mielerestserver-miele-home-without-cloud-possible/840093)** contributors — for surfacing SuperVision, model quirks, and the OTA hosts.

If you find Miele@home material elsewhere that ought to be credited here, please open a PR.
