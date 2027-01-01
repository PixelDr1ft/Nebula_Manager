# Nebula Manager — Phase 4 QA Baseline Audit

- **Source:** `Nebula_manager.py`
- **Total Commands:** 257 (135 prefix, 98 hybrid, 24 slash)
- **Event Handlers:** 6
- **UI Views & Modals:** 43
- **Background Tasks:** 12
- **SQLite Tables:** 74

## Events
- `on_message` (line 1513)
- `on_ready` (line 1881)
- `on_command_error` (line 1962)
- `on_guild_join` (line 2255)
- `on_raw_reaction_add` (line 3920)
- `on_raw_reaction_remove` (line 3948)

## Background Tasks
- `_prewarm_gemini_models(`
- `_runner(`
- `_send_startup_health_embed(`
- `auto_backup_worker(`
- `autoreset_worker(`
- `close_after_duration(`
- `daily_checkup_worker(`
- `dashboard_heartbeat_worker(`
- `delayed_hint(`
- `runner(`
- `self._turn_timeout(self.turn`
- `ticket_inactivity_worker(`

## UI Views & Modals
- `HelpCommandSearchModal` (discord.ui.Modal, line 564)
- `HelpCommandSelectView` (discord.ui.View, line 628)
- `LegacyEmbedPager` (discord.ui.View, line 743)
- `HelpPager` (discord.ui.View, line 784)
- `AIResponseLayoutView` (discord.ui.LayoutView, line 2364)
- `TicketAISummaryLayoutView` (discord.ui.LayoutView, line 2503)
- `UserInfoView` (discord.ui.View, line 34)
- `AuditLogPagerView` (discord.ui.View, line 150)
- `HealthRefreshView` (discord.ui.View, line 675)
- `ActivityLeaderboardView` (discord.ui.View, line 783)
- `NumberedPollView` (discord.ui.View, line 28)
- `GiveawayView` (discord.ui.View, line 287)
- `TicTacToeView` (discord.ui.View, line 557)
- `TicTacToeDrawResponse` (discord.ui.View, line 899)
- `TicTacToeLobby` (discord.ui.View, line 926)
- `TicTacToeChallenge` (discord.ui.View, line 974)
- `LTCWalletView` (discord.ui.View, line 115)
- `ChannelDeleteCountdownView` (discord.ui.View, line 314)
- `ModListPagerView` (discord.ui.View, line 480)
- `SnipePagerView` (discord.ui.View, line 615)
- `SnipeAllPagerView` (discord.ui.View, line 850)
- `EditSnipePagerView` (discord.ui.View, line 947)
- `RemindersView` (discord.ui.View, line 1058)
- `ReactionCheckView` (discord.ui.View, line 1296)
- `OrderStaffActionView` (discord.ui.LayoutView, line 195)
- `OrderTransferSelectView` (discord.ui.View, line 549)
- `OrderTransferDecisionView` (discord.ui.View, line 592)
- `OrderDetailsModal` (discord.ui.Modal, line 655)
- `OrderPanelView` (discord.ui.View, line 763)
- `NebulaPublicOrderPanel` (discord.ui.View, line 859)
- `OrderListPagerView` (discord.ui.View, line 892)
- `MyOrdersPagerView` (discord.ui.View, line 1011)
- `OrderFollowupPingStaffView` (discord.ui.View, line 1146)
- `OrderFollowupView` (discord.ui.View, line 1179)
- `TicketRequestModal` (discord.ui.Modal, line 167)
- `TicketPanelView` (discord.ui.View, line 265)
- `ExchangeDirectionView` (discord.ui.View, line 280)
- `MiddlemanTraderSelectView` (discord.ui.View, line 341)
- `TicketAddMemberView` (discord.ui.View, line 603)
- `TicketRenameModal` (discord.ui.Modal, line 608)
- `TicketControlView` (discord.ui.LayoutView, line 679)
- `TicketCloseCountdownView` (discord.ui.View, line 1263)
- `TicketInactivityView` (discord.ui.View, line 1520)

## SQLite Tables
`action_log_channels`, `active_polls`, `activity_config`, `activity_roles`, `activity_stats`, `afk_status`, `ai_chat_history`, `ai_disabled_targets`, `ai_settings`, `autoreactors`, `autoresets`, `autoresponders`, `blocked_terms`, `bot_log_channels`, `command_roles`, `command_usage_stats`, `custom_command_aliases`, `edited_message_cache`, `error_alert_config`, `giveaway_entries`, `giveaways`, `guild_settings`, `litecoin_addresses`, `lockdown_snapshots`, `locked_commands`, `mass_vacation_snapshots`, `moderator_action_stats`, `nebula_audit_events`, `number_guess_cooldowns`, `number_guess_daily`, `number_guess_games`, `number_guess_points`, `number_guess_scores`, `number_guess_wins`, `order_dm_preferences`, `order_feedback`, `order_ticket_staff`, `order_transfers`, `poll_votes`, `reaction_roles`, `reminders`, `restock_history`, `restock_role_settings`, `restock_settings`, `role_messages`, `shop_blacklist`, `shop_inventory`, `shop_orders`, `shop_payments`, `shop_promo_rules`, `sticky_messages`, `stupid_messages`, `suggestion_settings`, `tempbans`, `temporary_roles`, `ticket_activity`, `ticket_alert_history`, `ticket_banners`, `ticket_config`, `ticket_feedback`, `ticket_hold`, `ticket_kind_categories`, `ticket_ping_cooldowns`, `ticket_ping_roles`, `ticket_settings`, `ticket_staff_activity`, `ticket_staff_performance_events`, `ticket_staff_performance_settings`, `tickets`, `ttt_player_stats`, `ttt_settings`, `ultraimmune_roles`, `vacation_snapshots`, `welcome_preferences`

## Command Inventory (257)
| Name | Type | Aliases | Params | Permission | Category |
|---|---|---|---|---|---|
| `addy` | hybrid | - | member | `use_application_commands` | 💰 Litecoin |
| `afk` | hybrid | - | reason | `use_application_commands` | Uncategorized |
| `ai` | hybrid | - | question, image | `use_application_commands` | 🎮 Games & Community |
| `aioff` | hybrid | - | target | `administrator` | ⚙️ Automation & Setup |
| `aion` | hybrid | - | target | `administrator` | ⚙️ Automation & Setup |
| `aistatus` | hybrid | - | - | `manage_guild` | ⚙️ Automation & Setup |
| `auditclear` | hybrid | - | confirmation | `administrator` | 📊 Logging & Analytics |
| `auditlog` | hybrid | - | filter_text | `view_audit_log` | 📊 Logging & Analytics |
| `auditsearch` | hybrid | - | query | `view_audit_log` | 📊 Logging & Analytics |
| `autoreset` | hybrid | - | channel, interval | `manage_channels` | ⚙️ Automation & Setup |
| `autoresetoff` | hybrid | - | channel_id | `use_application_commands` | Uncategorized |
| `avatar` | hybrid | - | member | `use_application_commands` | 🛠️ Utility & Info |
| `bal` | hybrid | - | target | `use_application_commands` | 💰 Litecoin |
| `banner` | hybrid | - | member | `use_application_commands` | 🛠️ Utility & Info |
| `bans` | hybrid | - | - | `ban_members` | 🛡️ Moderation |
| `boosts` | hybrid | - | - | `use_application_commands` | 📊 Logging & Analytics |
| `botinfo` | hybrid | - | - | `use_application_commands` | Uncategorized |
| `calc` | hybrid | calculator | expression | `use_application_commands` | Uncategorized |
| `cancelclose` | hybrid | - | - | `manage_channels` | 🎟️ Tickets |
| `cancelreminder` | hybrid | - | reminder_id | `use_application_commands` | Uncategorized |
| `channelinfo` | hybrid | - | - | `use_application_commands` | Uncategorized |
| `close` | hybrid | - | - | `manage_channels` | 🎟️ Tickets |
| `cmndstats` | hybrid | cmdstats, commandstats | member | `use_application_commands` | 📊 Logging & Analytics |
| `commandlock` | hybrid | cmdlock, cmndlock | command_name | `manage_guild` | ⚙️ Automation & Setup |
| `commandunlock` | hybrid | cmdunlock, cmndunlock | command_name | `manage_guild` | ⚙️ Automation & Setup |
| `cs` | hybrid | - | - | `use_application_commands` | 🛠️ Utility & Info |
| `customer` | hybrid | - | member | `use_application_commands` | 🛒 Shop & Orders |
| `demo` | hybrid | - | member, role | `manage_roles` | 👑 Roles & Perms |
| `editsnipe` | hybrid | - | - | `use_application_commands` | Uncategorized |
| `embed` | hybrid | - | message | `manage_messages` | Uncategorized |
| `exchangepanel` | hybrid | - | - | `manage_guild` | 🛒 Shop & Orders |
| `fill` | hybrid | - | member, target_role | `manage_roles` | 👑 Roles & Perms |
| `gedit` | hybrid | - | giveaway_id, duration, winners, prize | `use_application_commands` | Uncategorized |
| `gend` | hybrid | - | giveaway_id | `use_application_commands` | Uncategorized |
| `glist` | hybrid | - | - | `use_application_commands` | Uncategorized |
| `greroll` | hybrid | - | giveaway_id | `use_application_commands` | Uncategorized |
| `gstart` | hybrid | - | duration, winners, prize | `use_application_commands` | Uncategorized |
| `guess` | hybrid | - | guess_input | `use_application_commands` | 🎮 Games & Community |
| `guesshint` | hybrid | - | - | `use_application_commands` | 🎮 Games & Community |
| `guessleaderboard` | hybrid | guesslb | - | `use_application_commands` | 🎮 Games & Community |
| `guessstart` | hybrid | - | minimum, maximum | `use_application_commands` | 🎮 Games & Community |
| `guessstop` | hybrid | - | - | `use_application_commands` | 🎮 Games & Community |
| `help` | hybrid | commands | category | `use_application_commands` | 🛠️ Utility & Info |
| `history` | hybrid | - | member | `view_audit_log` | 🛠️ Utility & Info |
| `lock` | hybrid | - | - | `manage_channels` | 🛡️ Moderation |
| `ltcprice` | hybrid | - | - | `use_application_commands` | 💰 Litecoin |
| `middleman` | hybrid | - | - | `use_application_commands` | 🎟️ Tickets |
| `modstats` | hybrid | - | member | `use_application_commands` | 📊 Logging & Analytics |
| `muted` | hybrid | - | - | `moderate_members` | 🛡️ Moderation |
| `mybal` | hybrid | - | - | `use_application_commands` | 💰 Litecoin |
| `myorders` | hybrid | - | - | `use_application_commands` | 🛒 Shop & Orders |
| `nick` | hybrid | - | member, nickname | `manage_nicknames` | 🛠️ Utility & Info |
| `nuke` | hybrid | - | channel | `manage_channels` | 🛡️ Moderation |
| `order` | hybrid | - | - | `use_application_commands` | 🛒 Shop & Orders |
| `orderdone` | hybrid | - | order_id | `manage_channels` | 🛒 Shop & Orders |
| `orderlist` | hybrid | - | - | `use_application_commands` | 🛒 Shop & Orders |
| `orderstats` | hybrid | - | - | `use_application_commands` | 🛒 Shop & Orders |
| `orderstatus` | hybrid | - | order_id, status | `manage_channels` | 🛒 Shop & Orders |
| `panel` | hybrid | - | - | `use_application_commands` | 🎟️ Tickets |
| `panelbs` | hybrid | - | - | `use_application_commands` | 🎟️ Tickets |
| `paymentadd` | hybrid | - | order_id, amount, currency, method, reference | `manage_guild` | 🛒 Shop & Orders |
| `ping` | hybrid | - | - | `use_application_commands` | 🛠️ Utility & Info |
| `poll` | hybrid | - | duration, poll_content | `use_application_commands` | 🎮 Games & Community |
| `promo` | hybrid | - | member, role | `manage_roles` | 👑 Roles & Perms |
| `purge` | hybrid | - | amount | `manage_messages` | 🛡️ Moderation |
| `remind` | hybrid | - | duration, message | `use_application_commands` | ⚙️ Automation & Setup |
| `reminders` | hybrid | - | - | `use_application_commands` | Uncategorized |
| `removerole` | hybrid | - | member, role | `manage_roles` | 👑 Roles & Perms |
| `restock` | hybrid | - | details | `manage_guild` | 🛒 Shop & Orders |
| `role` | hybrid | - | member, role | `manage_roles` | 👑 Roles & Perms |
| `roleinfo` | hybrid | - | role | `use_application_commands` | 🛠️ Utility & Info |
| `rolemsg` | hybrid | - | message | `use_application_commands` | Uncategorized |
| `roles` | hybrid | - | - | `use_application_commands` | Uncategorized |
| `rr` | hybrid | - | channel, message_id, emoji, role | `manage_roles` | 🎮 Games & Community |
| `say` | hybrid | - | message | `manage_messages` | Uncategorized |
| `serverinfo` | hybrid | - | - | `use_application_commands` | 🛠️ Utility & Info |
| `setaddy` | hybrid | setaddress | address | `use_application_commands` | 💰 Litecoin |
| `slowmode` | hybrid | - | seconds | `manage_channels` | 🛡️ Moderation |
| `snipe` | hybrid | - | index | `use_application_commands` | 🛠️ Utility & Info |
| `stats` | hybrid | - | - | `use_application_commands` | 📊 Logging & Analytics |
| `steal` | hybrid | - | emoji | `manage_emojis_and_stickers` | 🛠️ Utility & Info |
| `sticky` | hybrid | - | message | `manage_messages` | ⚙️ Automation & Setup |
| `stupid` | hybrid | - | message | `use_application_commands` | 🛡️ Moderation |
| `suggest` | hybrid | - | suggestion | `use_application_commands` | 🎮 Games & Community |
| `suggestchannel` | hybrid | - | channel | `use_application_commands` | 🎮 Games & Community |
| `supportpanel` | hybrid | - | - | `use_application_commands` | 🎟️ Tickets |
| `sync` | hybrid | - | - | `manage_guild` | 🛠️ Utility & Info |
| `tempban` | hybrid | - | user_id, duration, reason | `ban_members` | 🛡️ Moderation |
| `temprole` | hybrid | - | member, role, duration | `use_application_commands` | Uncategorized |
| `temproles` | hybrid | - | member | `use_application_commands` | Uncategorized |
| `ticketclaim` | hybrid | - | - | `use_application_commands` | 🎟️ Tickets |
| `ticketpanel` | hybrid | - | - | `manage_guild` | 🎟️ Tickets |
| `ticketunclaim` | hybrid | - | - | `use_application_commands` | 🎟️ Tickets |
| `transcript` | hybrid | - | channel | `manage_channels` | 🎟️ Tickets |
| `unlock` | hybrid | - | - | `manage_channels` | 🛡️ Moderation |
| `unsticky` | hybrid | - | - | `manage_messages` | ⚙️ Automation & Setup |
| `uptime` | hybrid | - | - | `use_application_commands` | Uncategorized |
| `userinfo` | hybrid | - | member | `use_application_commands` | 🛠️ Utility & Info |
| `activity` | prefix | rank | member | `use_application_commands` | Uncategorized |
| `activityoff` | prefix | - | - | `use_application_commands` | Uncategorized |
| `activityon` | prefix | - | - | `use_application_commands` | Uncategorized |
| `activityrole` | prefix | - | min_xp, role | `use_application_commands` | Uncategorized |
| `activitysetup` | prefix | - | - | `use_application_commands` | Uncategorized |
| `activitytop` | prefix | actlb | - | `use_application_commands` | Uncategorized |
| `add` | prefix | - | member | `manage_channels` | 🎟️ Tickets |
| `aireset` | prefix | forgetai | - | `use_application_commands` | Uncategorized |
| `alert` | prefix | - | message | `manage_channels` | Uncategorized |
| `alertlog` | prefix | - | - | `manage_channels` | 📊 Logging & Analytics |
| `alertstats` | prefix | - | - | `manage_channels` | 📊 Logging & Analytics |
| `an` | prefix | - | message | `mention_everyone` | 🎮 Games & Community |
| `anai` | prefix | announceai | prompt | `mention_everyone` | 🎮 Games & Community |
| `auditai` | prefix | - | question | `view_audit_log` | 📊 Logging & Analytics |
| `autoreact` | prefix | - | - | `manage_guild` | ⚙️ Automation & Setup |
| `autoresponder` | prefix | ar | - | `manage_guild` | ⚙️ Automation & Setup |
| `autorole` | prefix | - | role | `manage_guild` | ⚙️ Automation & Setup |
| `ban` | prefix | - | member, reason | `ban_members` | 🛡️ Moderation |
| `blacklist` | prefix | - | member, reason | `manage_guild` | 🛒 Shop & Orders |
| `blacklistcheck` | prefix | - | member | `use_application_commands` | 🛒 Shop & Orders |
| `botconfig` | prefix | - | - | `use_application_commands` | ⚙️ Automation & Setup |
| `botstatus` | prefix | - | - | `use_application_commands` | ⚙️ Automation & Setup |
| `brandname` | prefix | - | name | `use_application_commands` | ⚙️ Automation & Setup |
| `checkup` | prefix | - | - | `administrator` | 📊 Logging & Analytics |
| `commandroles` | prefix | - | command_name | `manage_guild` | Uncategorized |
| `convert` | prefix | - | expression | `use_application_commands` | Uncategorized |
| `deafen` | prefix | - | member | `deafen_members` | Uncategorized |
| `dlt` | prefix | - | channel | `manage_channels` | 🛡️ Moderation |
| `dmorderstatus` | prefix | - | - | `use_application_commands` | 🛒 Shop & Orders |
| `embedai` | prefix | - | prompt | `manage_messages` | 🎮 Games & Community |
| `erroralert` | prefix | - | - | `use_application_commands` | Uncategorized |
| `erroralertoff` | prefix | - | - | `use_application_commands` | Uncategorized |
| `erroralerton` | prefix | - | - | `use_application_commands` | Uncategorized |
| `footertext` | prefix | - | text_value | `use_application_commands` | ⚙️ Automation & Setup |
| `forceon` | prefix | botstart | - | `administrator` | Uncategorized |
| `forcestop` | prefix | - | - | `administrator` | Uncategorized |
| `guessdaily` | prefix | - | - | `use_application_commands` | 🎮 Games & Community |
| `health` | prefix | - | - | `use_application_commands` | Uncategorized |
| `hide` | prefix | - | - | `manage_channels` | Uncategorized |
| `hold` | prefix | - | - | `manage_channels` | 🎟️ Tickets |
| `kick` | prefix | - | member, reason | `kick_members` | 🛡️ Moderation |
| `leaveserver` | prefix | - | server_id | `use_application_commands` | Uncategorized |
| `lockdown` | prefix | - | - | `manage_guild` | Uncategorized |
| `modchannel` | prefix | - | channel | `manage_guild` | 📊 Logging & Analytics |
| `modlog` | prefix | - | channel | `use_application_commands` | ⚙️ Automation & Setup |
| `munvac` | prefix | - | - | `moderate_members` | Uncategorized |
| `mute` | prefix | - | member, duration, reason | `moderate_members` | 🛡️ Moderation |
| `mvac` | prefix | - | - | `moderate_members` | Uncategorized |
| `offphoto` | prefix | - | - | `administrator` | ⚙️ Automation & Setup |
| `onphoto` | prefix | - | - | `administrator` | ⚙️ Automation & Setup |
| `ordercancel` | prefix | - | order_id, reason | `manage_channels` | 🛒 Shop & Orders |
| `orderfeedback` | prefix | - | order_id, rating, comment | `use_application_commands` | 🛒 Shop & Orders |
| `orderinfo` | prefix | - | order_id | `manage_channels` | 🛒 Shop & Orders |
| `orderpanel` | prefix | - | - | `manage_guild` | 🛒 Shop & Orders |
| `ordersearch` | prefix | orderhistory | member | `use_application_commands` | 🛒 Shop & Orders |
| `panelbanner` | prefix | - | image_url | `use_application_commands` | Uncategorized |
| `panelcolour` | prefix | - | colour | `use_application_commands` | Uncategorized |
| `panelconfig` | prefix | - | - | `use_application_commands` | Uncategorized |
| `paymenthistory` | prefix | - | order_id | `manage_channels` | 🛒 Shop & Orders |
| `paymentremove` | prefix | - | payment_id, reason | `use_application_commands` | 🛒 Shop & Orders |
| `perm` | prefix | - | command_name, role | `manage_guild` | 👑 Roles & Perms |
| `permall` | prefix | - | action, role | `manage_guild` | 👑 Roles & Perms |
| `permcheck` | prefix | - | command_name, member | `manage_guild` | 👑 Roles & Perms |
| `permclear` | prefix | - | command_name | `manage_guild` | 👑 Roles & Perms |
| `permlist` | prefix | - | - | `manage_guild` | 👑 Roles & Perms |
| `permreset` | prefix | - | - | `manage_guild` | 👑 Roles & Perms |
| `permsfor` | prefix | - | role | `manage_guild` | 👑 Roles & Perms |
| `pollai` | prefix | - | notes | `use_application_commands` | 🎮 Games & Community |
| `prefix` | prefix | - | new_prefix | `use_application_commands` | ⚙️ Automation & Setup |
| `promolimit` | prefix | - | first, second | `use_application_commands` | 👑 Roles & Perms |
| `promolist` | prefix | - | - | `use_application_commands` | 👑 Roles & Perms |
| `purgeuser` | prefix | - | member, amount | `manage_messages` | Uncategorized |
| `rc` | prefix | - | arguments | `use_application_commands` | 🛠️ Utility & Info |
| `remove` | prefix | - | member | `manage_channels` | 🎟️ Tickets |
| `resetnick` | prefix | - | member | `manage_nicknames` | Uncategorized |
| `restockai` | prefix | - | details | `manage_messages` | 🛒 Shop & Orders |
| `restockchannel` | prefix | - | channel | `use_application_commands` | 🛒 Shop & Orders |
| `restockrole` | prefix | - | role | `use_application_commands` | 🛒 Shop & Orders |
| `roleaccess` | prefix | - | role | `manage_guild` | Uncategorized |
| `rolechannel` | prefix | - | channel | `manage_guild` | 📊 Logging & Analytics |
| `rolecommands` | prefix | - | role | `manage_guild` | Uncategorized |
| `rolecompare` | prefix | - | role1, role2 | `manage_guild` | Uncategorized |
| `roleperms` | prefix | - | role | `manage_guild` | Uncategorized |
| `sayai` | prefix | - | prompt | `manage_messages` | 🎮 Games & Community |
| `serverinvite` | prefix | - | server_id | `use_application_commands` | Uncategorized |
| `servers` | prefix | guilds | - | `use_application_commands` | Uncategorized |
| `setlogchannel` | prefix | - | kind, channel | `use_application_commands` | ⚙️ Automation & Setup |
| `setorderpriority` | prefix | - | order_id, priority | `use_application_commands` | 🛒 Shop & Orders |
| `shophealthai` | prefix | - | - | `manage_guild` | 🛒 Shop & Orders |
| `slowmodeoff` | prefix | - | - | `manage_channels` | Uncategorized |
| `snipeall` | prefix | - | user | `use_application_commands` | Uncategorized |
| `snipeuser` | prefix | su | user, index | `use_application_commands` | Uncategorized |
| `softban` | prefix | - | member, reason | `ban_members` | Uncategorized |
| `spam` | prefix | - | count, message | `administrator` | 🎮 Games & Community |
| `spamstop` | prefix | - | - | `use_application_commands` | Uncategorized |
| `staffcompare` | prefix | - | first, second | `use_application_commands` | 📊 Logging & Analytics |
| `staffhistory` | prefix | - | member | `use_application_commands` | 📊 Logging & Analytics |
| `staffleaderboard` | prefix | - | - | `use_application_commands` | 📊 Logging & Analytics |
| `staffperformance` | prefix | - | action | `use_application_commands` | 📊 Logging & Analytics |
| `staffreport` | prefix | - | period | `use_application_commands` | 📊 Logging & Analytics |
| `staffstats` | prefix | - | member | `use_application_commands` | 📊 Logging & Analytics |
| `startdmorder` | prefix | - | - | `use_application_commands` | 🛒 Shop & Orders |
| `stopdmorder` | prefix | - | - | `use_application_commands` | 🛒 Shop & Orders |
| `suggestai` | prefix | - | suggestion | `use_application_commands` | 🎮 Games & Community |
| `ticketai` | prefix | summaryai | channel | `manage_channels` | 🎟️ Tickets |
| `ticketcategory` | prefix | - | kind, category | `manage_guild` | 🎟️ Tickets |
| `ticketclaimrole` | prefix | - | role | `manage_guild` | 🎟️ Tickets |
| `ticketconfig` | prefix | - | - | `use_application_commands` | 🎟️ Tickets |
| `ticketlimit` | prefix | - | amount | `manage_guild` | 🎟️ Tickets |
| `ticketlimitoff` | prefix | - | - | `manage_guild` | 🎟️ Tickets |
| `ticketlock` | prefix | - | - | `manage_channels` | 🎟️ Tickets |
| `ticketlog` | prefix | - | channel | `manage_guild` | 🎟️ Tickets |
| `ticketpingrole` | prefix | - | args | `use_application_commands` | 🎟️ Tickets |
| `ticketrename` | prefix | - | name | `manage_channels` | 🎟️ Tickets |
| `ticketstats` | prefix | - | - | `use_application_commands` | 🎟️ Tickets |
| `ticketviewrole` | prefix | - | role | `manage_guild` | 🎟️ Tickets |
| `ticketwelcome` | prefix | - | message | `use_application_commands` | 🎟️ Tickets |
| `transfer` | prefix | - | member | `manage_channels` | 🎟️ Tickets |
| `ttt` | prefix | - | player1, player2 | `use_application_commands` | 🎮 Games & Community |
| `tttmode` | prefix | - | mode | `administrator` | 🎮 Games & Community |
| `tttp` | prefix | - | - | `use_application_commands` | 🎮 Games & Community |
| `ultraimmune` | prefix | - | action, role | `manage_guild` | 👑 Roles & Perms |
| `unban` | prefix | - | user_id, reason | `ban_members` | 🛡️ Moderation |
| `unblacklist` | prefix | - | member | `manage_guild` | 🛒 Shop & Orders |
| `undeafen` | prefix | - | member | `deafen_members` | Uncategorized |
| `unhide` | prefix | - | - | `manage_channels` | Uncategorized |
| `unlockdown` | prefix | - | - | `manage_guild` | Uncategorized |
| `unmute` | prefix | - | member | `moderate_members` | 🛡️ Moderation |
| `unperm` | prefix | - | command_name, role | `manage_guild` | Uncategorized |
| `unvac` | prefix | - | - | `use_application_commands` | Uncategorized |
| `vac` | prefix | - | - | `use_application_commands` | Uncategorized |
| `welcome` | prefix | - | channel, message | `manage_guild` | ⚙️ Automation & Setup |
| `welcomeconfig` | prefix | - | - | `use_application_commands` | ⚙️ Automation & Setup |
| `welcomeoff` | prefix | - | - | `use_application_commands` | ⚙️ Automation & Setup |
| `welcometext` | prefix | - | message | `use_application_commands` | ⚙️ Automation & Setup |
| `add` | slash | - | entry | `manage_channels` | 🎟️ Tickets |
| `add` | slash | - | alias, target_command | `manage_channels` | 🎟️ Tickets |
| `add` | slash | - | content | `manage_channels` | 🎟️ Tickets |
| `add` | slash | - | content | `manage_channels` | 🎟️ Tickets |
| `addexact` | slash | - | content | `use_application_commands` | Uncategorized |
| `banner` | slash | - | style | `use_application_commands` | 🛠️ Utility & Info |
| `clear` | slash | - | - | `use_application_commands` | Uncategorized |
| `clear` | slash | - | - | `use_application_commands` | Uncategorized |
| `clear` | slash | - | - | `use_application_commands` | Uncategorized |
| `list` | slash | - | - | `use_application_commands` | Uncategorized |
| `list` | slash | - | - | `use_application_commands` | Uncategorized |
| `list` | slash | - | - | `use_application_commands` | Uncategorized |
| `list` | slash | - | - | `use_application_commands` | Uncategorized |
| `message` | slash | - | message | `use_application_commands` | Uncategorized |
| `off` | slash | - | - | `use_application_commands` | Uncategorized |
| `on` | slash | - | - | `use_application_commands` | Uncategorized |
| `preview` | slash | - | - | `use_application_commands` | Uncategorized |
| `remove` | slash | - | entry | `manage_channels` | 🎟️ Tickets |
| `remove` | slash | - | alias | `manage_channels` | 🎟️ Tickets |
| `remove` | slash | delete | trigger | `manage_channels` | 🎟️ Tickets |
| `remove` | slash | delete | trigger | `manage_channels` | 🎟️ Tickets |
| `role` | slash | - | role | `manage_roles` | 👑 Roles & Perms |
| `set` | slash | - | channel | `use_application_commands` | Uncategorized |
| `settings` | slash | - | - | `use_application_commands` | Uncategorized |
