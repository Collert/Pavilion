# Changelog

Release Please adds each new release at the top of this file, from the `feat:` and `fix:` commits since the last one.
The Pavilion POS Android app has its own changelog: `android/CHANGELOG.md`.

## [2.3.1](https://github.com/Collert/Pavilion/compare/v2.3.0...v2.3.1) (2026-12-19)


### Bug Fixes

* **email:** Post Office errors are shown as Post Office's, and push set-up can't block email ([74818c8](https://github.com/Collert/Pavilion/commit/74818c8c222a9dcb786ae507be0b1072ab22dcb1))
* **email:** Post Office errors are shown as Post Office's, and push set-up can't block email ([3ed4717](https://github.com/Collert/Pavilion/commit/3ed4717b609d01b15c9132d077c35f4c38f7fb45))
* **staff:** screens keep to the screen's height on older browsers ([e7e6d0e](https://github.com/Collert/Pavilion/commit/e7e6d0efc1f3c3e92006302be4d92acc1893073f))
* **store:** checkout says how far ahead you can order, and a Later tile opens a calendar of the other days ([0d3e7d9](https://github.com/Collert/Pavilion/commit/0d3e7d96595e9cb4240485e694ebafaa390e73cb))
* **store:** checkout says when pickup or delivery is off, not just that you're closed ([d57ec4f](https://github.com/Collert/Pavilion/commit/d57ec4fe300003a15f231c10df424a53be58ab47))
* **store:** the footer stays at the bottom of short pages ([5f96234](https://github.com/Collert/Pavilion/commit/5f96234608c125334f10c1d550c9a49dee6306ec))

## [2.3.0](https://github.com/Collert/Pavilion/compare/v2.2.0...v2.3.0) (2026-12-15)


### Features

* **email:** customers, staff and the monthly menu email live in Post Office ([b62b054](https://github.com/Collert/Pavilion/commit/b62b054ebfcb66a50a0be662a7c158d92957ae4e))
* **email:** event emails are templates staff can restyle in Post Office ([c2dcf48](https://github.com/Collert/Pavilion/commit/c2dcf485ea8ba5f270af917c1fc5e521eb3fa626))
* **email:** news and notifications go to the store's customers list in Post Office ([0b4fc84](https://github.com/Collert/Pavilion/commit/0b4fc841ba32073f3ea982d4eba83e6dcea67e6a))
* **email:** one News and offers switch, sent to the marketing list you pick in Post Office ([e286b7b](https://github.com/Collert/Pavilion/commit/e286b7b1841cd61b85e6ef5fd2d9058458409666))
* **email:** send email through Post Office, connected with one button ([f3b8e33](https://github.com/Collert/Pavilion/commit/f3b8e33e62dc64e5f5d8d0dcaf4ae4e4516ac4c8))
* **push:** each device has two switches, Orders and account, and News and offers ([0954cf5](https://github.com/Collert/Pavilion/commit/0954cf5877f625d3665370de7c8151d12b74a112))
* **push:** pick news per device, and turn notifications off from Post Office's preferences ([a14ceee](https://github.com/Collert/Pavilion/commit/a14ceee1bef71c306fe67fe6f38e2e8ac5095701))
* **push:** Post Office campaigns can send push notifications to the store's customers ([33cf1ad](https://github.com/Collert/Pavilion/commit/33cf1ad70ba96dccc0c09099b3276fa83208ef6d))
* **store:** pay with Apple Pay and Google Pay at checkout ([da3b7c8](https://github.com/Collert/Pavilion/commit/da3b7c8daf47c9eb6b1d146d43d9ee41a419de8d))


### Bug Fixes

* **email:** a newsletter list just made in Post Office shows up on the Email page ([3499fbc](https://github.com/Collert/Pavilion/commit/3499fbc13612e4305169a76a14cd2a4ae557d572))
* **email:** event emails through Post Office look like they used to again ([997b8a5](https://github.com/Collert/Pavilion/commit/997b8a5bb0ac6793f2b3e971965ed9b07b0b91b2))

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
