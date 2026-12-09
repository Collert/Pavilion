# Changelog

Release Please adds each new release at the top of this file, from the `feat:` and `fix:` commits since the last one.
The Pavilion POS Android app has its own changelog: `android/CHANGELOG.md`.

## 2.2.0 (2026-12-09)

The first tagged release. Everything before it is summarized below from the commit history.

### Features

* **register:** take cards with Tap to Pay when running in the Pavilion POS Android app
* **register:** hear the voice channel, and light up Talk when someone speaks
* **register:** scan cards with any of the device's cameras
* **order marking:** auto steps count down from when the step is turned on
* **lock screen:** each computer's own last 3 sign-ins, people without a PIN included

## Earlier versions

These were never tagged; the numbers were assigned afterwards from the commit history.

### 2.1 (November 2026)

* Admin, store and account pages on phones
* Gift card page redesigned in Pavilion's look
* Translations: every JavaScript and template string extracted
* Several Pavilions can share one host (no fixed container names)

### 2.0 (October 2026): the rebuild

A redesign of the whole app and its data model. Upgrading from 1.x is not automatic:

* Store settings moved from environment variables to the admin's Store info page
* Media folders moved to the storage's root (migration 0033)
* Ingredients and stock are counted in their smallest unit (g, ml, pieces)
* POS, kitchen screens, inventory and admin require staff sign-in
* New menu model, pricing and register screens; several menus can be live; menu boards and screen editor
* Cookery, shifts and staff scheduling, voice channels and spoken order calls, events and services page,
  web push with listmonk campaigns, gift card and ingredient admin pages, Square Terminals per register

### 1.3 (February 2025)

* Admin dashboard, store branding, events in the admin panel, translations, receipts with tax details

### 1.2 (November 2024)

* Gift cards, card scanner on the order screen, cash drawer counting

### 1.1 (August 2024)

* Online store with online payments

### 1.0 (early 2024)

* The original POS: register, kitchen display, Square payments, order status screen
