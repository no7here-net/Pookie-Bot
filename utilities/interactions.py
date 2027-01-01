# Pookie Bot - Discord bot for GYATatouille
# Copyright (C) 2026 no7here
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.

# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

# ========================================================================

# Handles interactions like buttons
# Manages Accept / Ban buttons for invite system
# Shows saved media to bot admins
# Asks if forwarded messages are being reported & if reports are scams
# Asks what to do about scams sent whilst the bot was offline
# Asks before deleting what someone sent after they were quarantined by hand
# Changes page in wrapped
# Reports errors from any of them

import datetime
import discord
import functools
import json
import time
import traceback

from utilities import antiscam, media, reports
from utilities.embeds import Embeds
from utilities.output import Logger
from utilities.config import get_guild_config, get_emoji
from utilities.helpers import fetch_username, has_access, is_admin, is_locked_out, is_server_admin
from utilities.invites import process_verification, process_ban
from utilities.logs import fetch_message, fetch_versions
from utilities.posts import shorten
from utilities.scams import forget_message, learn_images
from utilities.wrapped import build_page, get_pages

# Messages with a button that's currently being dealt with
_busy_messages = set()

# Logs an error from a button & tells whoever pressed it, as discord.py reports these through the logging module which is disabled
async def report_error(interaction: discord.Interaction, error: Exception):
    Logger.error(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) triggered an unexpected error with the button \"{interaction.data.get("custom_id")}\". Check log.", "".join(traceback.format_exception(error)))
    embed = Embeds.error("An unexpected error occurred.")

    try:
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)
    except Exception as e:
        Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) could not be told about an error with a button. Check log.", str(e) or type(e).__name__)

# Passes errors from a dynamic button on to report_error(), as those don't have an error handler like views do
def handle_errors(callback):
    @functools.wraps(callback)
    async def wrapper(self, interaction: discord.Interaction):
        try:
            if await is_locked_out(interaction):
                Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to use the button \"{interaction.data.get("custom_id")}\" but was blocked as they're quarantined.")
                embed = Embeds.error("You don't have permission to do that.")
                await interaction.response.send_message(embed=embed, ephemeral=True)
                return

            await callback(self, interaction)
        except Exception as e:
            await report_error(interaction, e)

    return wrapper

# Stops the buttons on a message being used several times at once, as only the first one should count
def one_at_a_time(callback):
    @functools.wraps(callback)
    async def wrapper(self, interaction: discord.Interaction, *args):
        if interaction.message.id in _busy_messages:
            embed = Embeds.error("This is already being dealt with.")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        _busy_messages.add(interaction.message.id)

        try:
            await callback(self, interaction, *args)
        finally:
            _busy_messages.discard(interaction.message.id)

    return wrapper

# Updates the message a button is on. What the button did has already happened by now, so failing isn't an error to whoever pressed it
async def update_message(interaction: discord.Interaction, embed: discord.Embed, view: discord.ui.View = None):
    try:
        await interaction.message.edit(embed=embed, view=view)
    except Exception as e:
        Logger.warning(f"Failed to update a message after its button was used (Message ID: {interaction.message.id}). Check log.", str(e) or type(e).__name__)

class VerificationView(discord.ui.View):
    def __init__(self):
        # Disables timeout, required for persistent view
        super().__init__(timeout=None)

        # Dynamically evaluate and assign the emojis when the view is instantiated
        for child in self.children:
            if child.custom_id == "persistent_view:verify":
                child.emoji = discord.PartialEmoji.from_str(get_emoji("success"))
            elif child.custom_id == "persistent_view:ban":
                child.emoji = discord.PartialEmoji.from_str(get_emoji("error"))

    # Pass errors on, as discord.py would hide them
    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item):
        await report_error(interaction, error)

    # Verify button
    @discord.ui.button(
        style=discord.ButtonStyle.gray,
        emoji=discord.PartialEmoji.from_str(get_emoji("success")),
        custom_id="persistent_view:verify"
    )
    @one_at_a_time
    async def verify_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Grab verified role ID from config and check if the user has a role matching that ID
        server_config = get_guild_config(interaction.guild.id)
        verified_role_id = (server_config.get("roles") or {}).get("verified")

        # Block if they aren't verified or a bot admin, or if they're quarantined
        if not (any(role.id == verified_role_id for role in interaction.user.roles) or is_admin(interaction.user.id)) or await is_locked_out(interaction):
            Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to verify the member in a message but failed permission checks (Message ID: {interaction.message.id}).")
            embed = Embeds.error("You don't have permission to do that.")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True)

        Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) is attempting to verify a member (Message ID: {interaction.message.id}).")

        # Pass message ID to backend
        user_id, username = await process_verification(interaction.client, interaction.guild, interaction.message.id)

        if user_id:
            Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) verified \"{username}\" (ID: {user_id}).")

            # Overwrite original embed & remove buttons
            embed = Embeds.info(f"<@{user_id}> was verified by <@{interaction.user.id}>.")
            await update_message(interaction, embed)

            # Respond to ephemeral thinking
            embed = Embeds.success(f"<@{user_id}> has been verified.")
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) failed to verify a member (Message ID: {interaction.message.id}).")
            embed = Embeds.error("Failed to verify the user.")
            await interaction.followup.send(embed=embed, ephemeral=True)

    # Ban button
    @discord.ui.button(
        style=discord.ButtonStyle.gray,
        emoji=discord.PartialEmoji.from_str(get_emoji("error")),
        custom_id="persistent_view:ban"
    )
    @one_at_a_time
    async def ban_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Require bot admin / user ban perms to run ban action, and block anyone quarantined
        if not (interaction.user.guild_permissions.ban_members or is_admin(interaction.user.id)) or await is_locked_out(interaction):
            Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to ban the member in a message but failed permission checks (Message ID: {interaction.message.id}).")
            embed = Embeds.error("You don't have permission to do that.")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True)

        reason = f"Gatekeeper ban executed by \"{interaction.user.name}\" (ID: {interaction.user.id})."

        user_id, username = await process_ban(interaction.client, interaction.guild, interaction.message.id, interaction.user.id, reason)

        if user_id:
            Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) initiated gatekeeper ban on \"{username}\" (ID: {user_id}).")

            # Overwrite original embed & remove buttons
            embed = Embeds.info(f"<@{user_id}> was banned by <@{interaction.user.id}>.")
            await update_message(interaction, embed)

            # Respond to ephemeral thinking
            embed = Embeds.success(f"<@{user_id}> has been banned.")
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) failed to initiate gatekeeper ban (Message ID: {interaction.message.id}).")

            embed = Embeds.error("Failed to ban the user.")
            await interaction.followup.send(embed=embed, ephemeral=True)

# Asks before deleting what someone sent after they were quarantined by hand, as they can't be brought back. Only whoever ran the command can see it
class DeleteView(discord.ui.View):
    def __init__(self, user_id: int, messages: dict):
        # Private messages can't be changed after 15 minutes
        super().__init__(timeout=840)

        self.user_id = user_id
        self.messages = messages
        self.message = None

        self.delete_button.emoji = discord.PartialEmoji.from_str(get_emoji("success"))
        self.keep_button.emoji = discord.PartialEmoji.from_str(get_emoji("error"))

    # Pass errors on, as discord.py would hide them
    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item):
        await report_error(interaction, error)

    # The buttons would stop working, so say that it wasn't confirmed
    async def on_timeout(self):
        if not self.message:
            return

        try:
            await self.message.edit(embed=Embeds.info(f"Nothing from <@{self.user_id}> was deleted, as it wasn't confirmed in time."), view=None)
        except Exception as e:
            Logger.warning(f"Failed to remove the buttons for deleting someone's messages (ID: {self.user_id}). Check log.", str(e) or type(e).__name__)

    @discord.ui.button(style=discord.ButtonStyle.gray, label="Delete them")
    @one_at_a_time
    async def delete_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        # They could have been quarantined themselves since running the command
        if await is_locked_out(interaction):
            embed = Embeds.error("You don't have permission to do that.")
            await interaction.response.edit_message(embed=embed, view=None)
            return

        self.stop()

        embed = Embeds.info(f"Deleting {len(self.messages):,} message(s). This can take a while if there are a lot of them.")
        await interaction.response.edit_message(embed=embed, view=None)

        deleted = await antiscam.delete_by_hand(interaction.guild, self.user_id, interaction.user.id, self.messages)
        Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) deleted {deleted} message(s) from a quarantined user (ID: {self.user_id}).")

        if deleted == len(self.messages):
            embed = Embeds.success(f"{deleted:,} message(s) from <@{self.user_id}> were deleted.")
        else:
            embed = Embeds.warning(f"Only {deleted:,} of {len(self.messages):,} message(s) from <@{self.user_id}> were deleted.")
        await interaction.edit_original_response(embed=embed)

    @discord.ui.button(style=discord.ButtonStyle.gray, label="Keep them")
    @one_at_a_time
    async def keep_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()

        embed = Embeds.info(f"Nothing from <@{self.user_id}> was deleted.")
        await interaction.response.edit_message(embed=embed, view=None)

# Button on log posts for viewing saved media. The ID is part of the button itself, so it carries on working after a restart
class MediaButton(discord.ui.DynamicItem[discord.ui.Button], template=r"media:(?P<kind>message|user):(?P<id>\d+)"):
    def __init__(self, kind: str, reference_id: int):
        super().__init__(discord.ui.Button(
            style=discord.ButtonStyle.gray,
            label="View media" if kind == "message" else "View profile images",
            custom_id=f"media:{kind}:{reference_id}"
        ))
        self.kind = kind
        self.reference_id = reference_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["kind"], int(match["id"]))

    @handle_errors
    async def callback(self, interaction: discord.Interaction):
        # Being able to see the log channel isn't enough to see the media itself
        if not is_admin(interaction.user.id):
            Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to view saved media (ID: {self.reference_id}) but was blocked as they do not have permission.")
            embed = Embeds.error("You don't have permission to do that.")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True, thinking=True)

        await send_media(interaction, self.kind, self.reference_id)

# Creates a view with just the media button
def create_media_view(kind: str, reference_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(MediaButton(kind, reference_id))
    return view

# Button for trying to save a file again after it failed
class RetryButton(discord.ui.DynamicItem[discord.ui.Button], template=r"retry:(?P<id>[0-9a-f-]{36})"):
    def __init__(self, event_uuid: str):
        super().__init__(discord.ui.Button(
            style=discord.ButtonStyle.gray,
            label="Try again",
            custom_id=f"retry:{event_uuid}"
        ))
        self.event_uuid = event_uuid

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["id"])

    @handle_errors
    @one_at_a_time
    async def callback(self, interaction: discord.Interaction):
        if not is_admin(interaction.user.id):
            embed = Embeds.error("You don't have permission to do that.")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True, thinking=True)

        event_uuids = await media.retry_failed(event_uuid=self.event_uuid)
        original = interaction.message.embeds[0]

        if not event_uuids and await media.is_pending(self.event_uuid):
            embed = Embeds.info("This is already being tried. Check again in a minute.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        # It could have been saved when the bot started, or by using the command
        if not event_uuids:
            embed = Embeds.info("There's nothing to try again, as it has been saved or removed since.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            await update_message(interaction, original)
            return

        result = await send_retry(interaction, event_uuids)

        # Leave the button there if it might be needed again
        if result.get("saved"):
            original.add_field(name="Tried again", value="It's saved now.")
            await update_message(interaction, original)

# Creates a view with just the button for trying again
def create_retry_view(event_uuid: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(RetryButton(event_uuid))
    return view

# Buttons for saying whether something forwarded to the bot is being reported, which also carry on working after a restart
class ReportButton(discord.ui.DynamicItem[discord.ui.Button], template=r"report:(?P<answer>yes|no):(?P<id>\d+)"):
    def __init__(self, answer: str, message_id: int):
        super().__init__(discord.ui.Button(
            style=discord.ButtonStyle.gray,
            label="Yes" if answer == "yes" else "No",
            emoji=discord.PartialEmoji.from_str(get_emoji("success" if answer == "yes" else "error")),
            custom_id=f"report:{answer}:{message_id}"
        ))
        self.answer = answer
        self.message_id = message_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["answer"], int(match["id"]))

    @handle_errors
    @one_at_a_time
    async def callback(self, interaction: discord.Interaction):
        # Remove the buttons straight away, so it can't be reported twice
        if self.answer == "no":
            embed = Embeds.info("Nothing was reported, as you didn't confirm.")
            await interaction.response.edit_message(embed=embed, view=None)
            return

        embed = Embeds.info("Checking your report. This can take a few seconds.")
        await interaction.response.edit_message(embed=embed, view=None)

        try:
            message = await interaction.user.fetch_message(self.message_id)
            embed = await reports.check_report(interaction.client, interaction.user, message)
        except discord.NotFound:
            embed = Embeds.error("The message you forwarded could not be found. Try forwarding it again.")
        except Exception as e:
            Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to report a message through DMs but it failed (Message ID: {self.message_id}). Check log.", str(e) or type(e).__name__)
            embed = Embeds.error("Failed to check your report. Try forwarding it again shortly.")

        await interaction.edit_original_response(embed=embed)

# Buttons on the log of a report for saying whether it's a scam, when that isn't clear
class ReviewButton(discord.ui.DynamicItem[discord.ui.Button], template=r"review:(?P<answer>yes|no):(?P<id>\d+)"):
    def __init__(self, answer: str, message_id: int):
        super().__init__(discord.ui.Button(
            style=discord.ButtonStyle.gray,
            label="It's a scam" if answer == "yes" else "It isn't a scam",
            emoji=discord.PartialEmoji.from_str(get_emoji("success" if answer == "yes" else "error")),
            custom_id=f"review:{answer}:{message_id}"
        ))
        self.answer = answer
        self.message_id = message_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["answer"], int(match["id"]))

    @handle_errors
    @one_at_a_time
    async def callback(self, interaction: discord.Interaction):
        if not is_admin(interaction.user.id):
            Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to review a report (Message ID: {self.message_id}) but was blocked as they do not have permission.")
            embed = Embeds.error("You don't have permission to do that.")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True, thinking=True)

        learnt = 0

        try:
            if self.answer == "yes":
                learnt = await learn_images(0, 0, self.message_id, "reported through DMs", by_admin=True)
            else:
                # Gemini or the text could still count it as a scam. Known ones are kept, as there could be both in the same message
                await forget_message(self.message_id, keep_known=True)
        except Exception as e:
            Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to say if a report is a scam (Message ID: {self.message_id}) but it failed. Check log.", str(e))
            embed = Embeds.error("Couldn't save that right now. Try again shortly.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) said a report {"is" if self.answer == "yes" else "isn't"} a scam, and {learnt} image(s) were learnt from it (Message ID: {self.message_id}).")

        # Say what was decided on the original & remove these buttons
        original = interaction.message.embeds[0]
        original.add_field(name="Scam", value=f"{"Yes" if self.answer == "yes" else "No"}, according to <@{interaction.user.id}>", inline=False)
        await update_message(interaction, original, create_media_view("message", self.message_id))

        if learnt:
            embed = Embeds.success(f"{learnt} image(s) will be recognised as scams from now on.")
        elif self.answer == "yes":
            embed = Embeds.warning("Nothing new was learnt, as the images are already known, too plain to recognise or no longer saved.")
        else:
            embed = Embeds.success("The report has been marked as not being a scam, so new images in it won't count as one.")
        await interaction.followup.send(embed=embed, ephemeral=True)

# Creates a view asking someone if they're reporting what they forwarded
def create_report_view(message_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(ReportButton("yes", message_id))
    view.add_item(ReportButton("no", message_id))
    return view

# Creates a view asking bot admins if a report is a scam, along with the media button
def create_review_view(message_id: int) -> discord.ui.View:
    view = create_media_view("message", message_id)
    view.add_item(ReviewButton("yes", message_id))
    view.add_item(ReviewButton("no", message_id))
    return view

# Buttons on the log of a scam that was sent whilst the bot was offline, for deciding what to do about it
class OfflineButton(discord.ui.DynamicItem[discord.ui.Button], template=r"offline:(?P<answer>yes|no):(?P<user_id>\d+):(?P<channel_id>\d+):(?P<id>\d+)"):
    def __init__(self, answer: str, user_id: int, channel_id: int, message_id: int):
        super().__init__(discord.ui.Button(
            style=discord.ButtonStyle.gray,
            label="Quarantine" if answer == "yes" else "Ignore",
            emoji=discord.PartialEmoji.from_str(get_emoji("success" if answer == "yes" else "error")),
            custom_id=f"offline:{answer}:{user_id}:{channel_id}:{message_id}"
        ))
        self.answer = answer
        self.user_id = user_id
        self.channel_id = channel_id
        self.message_id = message_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["answer"], int(match["user_id"]), int(match["channel_id"]), int(match["id"]))

    @handle_errors
    @one_at_a_time
    async def callback(self, interaction: discord.Interaction):
        # Same as the quarantine command, besides nobody being able to decide on their own messages
        if interaction.user.id == self.user_id or not is_server_admin(interaction.user):
            Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to decide on a scam sent whilst offline (Message ID: {self.message_id}) but was blocked as they do not have permission.")
            embed = Embeds.error("You don't have permission to do that.")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True, thinking=True)

        original = interaction.message.embeds[0]
        decision = "Ignored"

        if self.answer == "yes":
            fields = {field.name: field.value for field in original.fields}
            message = await fetch_message(self.message_id)
            member = interaction.guild.get_member(self.user_id)
            username = member.name if member else await fetch_username(interaction.client, self.user_id)

            # Webhooks & apps that aren't in the server can only have their messages deleted
            can_quarantine = bool(member) or not (message or {}).get("is_bot")
            decision = "Quarantined" if can_quarantine else "Messages deleted"

            await antiscam.respond(interaction.guild, self.user_id, username, {
                "reason": fields.get("Reason"),
                "confidence": int(fields.get("Confidence").rstrip("%")),
                "image": fields.get("Image"),
                "phrases": fields.get("Phrases").split("\n") if fields.get("Phrases") else None,
                "ai": fields.get("AI"),
                "messages": {self.message_id: self.channel_id},
                "channel_id": self.channel_id,
                "sent_at": discord.utils.snowflake_time(self.message_id),
                "added_by_id": interaction.user.id
            }, can_quarantine)

        Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) {"dealt with" if self.answer == "yes" else "ignored"} a scam sent whilst the bot was offline (Message ID: {self.message_id}).")

        # Say what was decided on the original & remove these buttons
        original.add_field(name="Decision", value=f"{decision} by <@{interaction.user.id}>", inline=False)
        await update_message(interaction, original, create_media_view("message", self.message_id))

        if self.answer == "yes":
            embed = Embeds.success(f"<@{self.user_id}> has been dealt with. The moderation log says if there's anything that couldn't be done.")
        else:
            embed = Embeds.success("Nothing was done about the message.")
        await interaction.followup.send(embed=embed, ephemeral=True)

# Creates a view asking what to do about a scam that was sent whilst the bot was offline, along with the media button
def create_offline_view(user_id: int, channel_id: int, message_id: int) -> discord.ui.View:
    view = create_media_view("message", message_id)
    view.add_item(OfflineButton("yes", user_id, channel_id, message_id))
    view.add_item(OfflineButton("no", user_id, channel_id, message_id))
    return view

# Waits for files that are being tried again & says how each of them went
async def send_retry(interaction: discord.Interaction, event_uuids: list) -> dict:
    Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) is trying to save {len(event_uuids)} file(s) again that failed before.")
    result = await media.wait_for_retry(event_uuids)
    failed = result.get("failed")
    description = f"Saved {result.get("saved")} of {len(event_uuids)} file(s)."

    if result.get("pending"):
        description += f" {result.get("pending")} are still being tried, and will be logged once they're saved."

    if result.get("purged"):
        description += f" {result.get("purged")} won't be, as what's in them was purged."

    for item in failed[:10]:
        description += f"\n- **{discord.utils.escape_markdown(item.get("filename")[:80])}** from {item.get("source")} - {shorten(item.get("error") or "Unknown error.", 200)}"

    if len(failed) > 10:
        description += f"\n...and {len(failed) - 10} more that failed."

    # Names & errors can be long
    description = shorten(description, 4000)
    embed = Embeds.warning(description) if failed or result.get("purged") else Embeds.success(description)
    await interaction.followup.send(embed=embed, ephemeral=True)

    return result

# Shows saved media from a message, or someone's saved profile pictures & banners. The interaction must already be deferred
async def send_media(interaction: discord.Interaction, kind: str, reference_id: int):
    try:
        entries = await media.fetch_media(kind, reference_id)
    except Exception as e:
        Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to view saved media (ID: {reference_id}) but the database could not be checked. Check log.", str(e))
        embed = Embeds.error("Couldn't check for saved media right now. Try again shortly.")
        await interaction.followup.send(embed=embed, ephemeral=True)
        return

    if not entries:
        embed = Embeds.error("There is no saved media for this.")
        await interaction.followup.send(embed=embed, ephemeral=True)
        return

    versions = []

    # The files can still be viewed without knowing which edit they're from
    try:
        if kind == "message":
            versions = await fetch_versions(reference_id)
    except Exception as e:
        Logger.warning(f"Failed to check which edit some saved media is from (Message ID: {reference_id}). Check log.", str(e))

    # Put everything from the same version of a message together
    found = [(entry, _find_version(entry, versions)) for entry in entries]

    if kind == "message":
        found.sort(key=lambda item: item[1].get("number"))

    pages = [_create_media_page()]
    last_number = None

    for count, (entry, version) in enumerate(found):
        # Discord only allows 10 files in each reply
        if pages[-1].get("count") >= 10:
            pages.append(_create_media_page())
            last_number = None

        result = await _describe_media(interaction, entry, pages[-1].get("size"))
        sent_at = f"<t:{int(version.get("timestamp").replace(tzinfo=datetime.UTC).timestamp())}:f>"

        if kind == "message":
            line = f"- {result.get("link")} - {result.get("note")}"
            header = f"\n**{f"Edit {version.get("number")}" if version.get("number") else "Original"}** - {sent_at}\n"

            if version.get("removed_in"):
                line += f"\n  - Removed in edit {version.get("removed_in")}"
        else:
            line = f"- {result.get("link")} - {sent_at} ({result.get("note")})"
            header = "\n"

        # Links are long, so carry on in another reply if they won't all fit
        if len(pages[-1].get("text")) + len(header) + len(line) > 3900:
            pages.append(_create_media_page())
            last_number = None

        # Nobody is going to look through more than this
        if len(pages) > 3:
            pages.pop()
            pages[-1]["text"] += f"\n...and {len(found) - count} more."

            if result.get("file"):
                result.get("file").close()
            break

        page = pages[-1]
        page["text"] += f"{header if version.get("number") != last_number else ""}{line}\n"
        page["count"] += 1
        last_number = version.get("number")

        if result.get("file"):
            page["files"].append(result.get("file"))
            page["size"] += entry.get("size") or 0

    Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) viewed saved media (ID: {reference_id}).")

    for page in pages:
        await interaction.followup.send(embed=Embeds.info(page.get("text")), files=page.get("files"), ephemeral=True)

# Button for a page of wrapped, a user ID of 0 is the whole server
class WrappedButton(discord.ui.DynamicItem[discord.ui.Button], template=r"wrapped:(?P<year>\d+):(?P<user_id>\d+):(?P<page>\w+)"):
    def __init__(self, year: int, user_id: int, page: str, disabled: bool = False):
        super().__init__(discord.ui.Button(
            style=discord.ButtonStyle.gray,
            label=page.capitalize(),
            custom_id=f"wrapped:{year}:{user_id}:{page}",
            disabled=disabled
        ))
        self.year = year
        self.user_id = user_id
        self.page = page

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(int(match["year"]), int(match["user_id"]), match["page"])

    @handle_errors
    async def callback(self, interaction: discord.Interaction):
        # People who aren't verified could see one that was shared
        if not has_access(interaction):
            embed = Embeds.error("You don't have permission to do that.")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        # Prevent Discord timing out. Shared ones open a private copy, or it would change page for everyone else
        if interaction.message.flags.ephemeral:
            await interaction.response.defer()
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)

        await send_wrapped(interaction, self.year, self.user_id, self.page)

# Button for opening your own wrapped from the server's
class MyWrappedButton(discord.ui.DynamicItem[discord.ui.Button], template=r"wrapped:(?P<year>\d+):mine"):
    def __init__(self, year: int):
        super().__init__(discord.ui.Button(
            style=discord.ButtonStyle.gray,
            label="See yours",
            custom_id=f"wrapped:{year}:mine",
            row=1
        ))
        self.year = year

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(int(match["year"]))

    @handle_errors
    async def callback(self, interaction: discord.Interaction):
        # People who aren't verified could see one that was shared
        if not has_access(interaction):
            embed = Embeds.error("You don't have permission to do that.")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        # Prevent Discord timing out
        await interaction.response.defer(ephemeral=True, thinking=True)

        await send_wrapped(interaction, self.year, interaction.user.id, "overview")

# Creates the buttons for wrapped, with the current page disabled
def create_wrapped_view(year: int, user_id: int, current_page: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)

    for page in get_pages(user_id):
        view.add_item(WrappedButton(year, user_id, page, page == current_page))

    if not user_id:
        view.add_item(MyWrappedButton(year))

    return view

# Shows a page of wrapped. The interaction must already be deferred
async def send_wrapped(interaction: discord.Interaction, year: int, user_id: int, page: str):
    try:
        embed = await build_page(interaction.client, interaction.guild, year, user_id, page)
    except Exception as e:
        Logger.error(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to view {year} wrapped but an exception occurred whilst working it out. Check log.", str(e) or type(e).__name__)
        embed = Embeds.error("Couldn't work out the stats right now. Try again shortly.")
        await interaction.followup.send(embed=embed, ephemeral=True)
        return

    if not embed:
        embed = Embeds.info(f"There is nothing to show for {year} yet.")
        await interaction.followup.send(embed=embed, ephemeral=True)
        return

    await interaction.edit_original_response(embed=embed, view=create_wrapped_view(year, user_id, page), allowed_mentions=discord.AllowedMentions.none())

# ================
# INTERNAL HELPERS
# ================

# Creates an empty reply for listing media in
def _create_media_page() -> dict:
    return {
        "text": f"Links stop working <t:{int(time.time() + 300)}:R>.\n",
        "count": 0,
        "files": [],
        "size": 0
    }

# Fetch a link to a saved file or why there isn't one, attaching it if it's small enough to go along with what's already attached
async def _describe_media(interaction: discord.Interaction, entry: dict, attached_size: int) -> dict:
    name = discord.utils.escape_markdown(entry.get("filename")[:80])
    file_hash = entry.get("file_hash")
    size = entry.get("size") or 0
    link = f"**{name}**"
    file = None

    try:
        if entry.get("status") == "pending":
            note = "still being saved, try again shortly"
        elif entry.get("status") == "failed":
            note = f"couldn't be saved: {shorten(entry.get("error") or "unknown error", 200).rstrip(".")}"
        elif entry.get("status") == "done" and entry.get("file_status") == "uploaded":
            link = f"[{name}]({await media.create_link(file_hash, 300)})"
            note = f"{size / 1024 ** 2:.2f} MB"
        elif entry.get("status") == "done" and entry.get("file_status") == "cached":
            path = media.get_cached_file(file_hash)

            # It isn't in Backblaze yet, so attach it instead if there's enough room along with the others
            if path and attached_size + size <= interaction.guild.filesize_limit:
                file = discord.File(path, filename=entry.get("filename"))
                note = "attached, as it's still being uploaded"
            else:
                note = "still being uploaded, try again shortly"
        elif "purged" in (entry.get("status"), entry.get("file_status")) or entry.get("status") == "blocked" or entry.get("file_status") == "purging":
            note = "purged"
        else:
            note = "isn't saved any more"
    except Exception as e:
        Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) tried to view a saved file (Hash: {file_hash}) but it could not be opened. Check log.", str(e))
        note = "couldn't be opened right now"

    return {
        "link": link,
        "note": note,
        "file": file
    }

# Works out which version of a message a file was first in & which edit removed it, going by when it was saved if that can't be told from the message
def _find_version(entry: dict, versions: list) -> dict:
    def is_in(version: dict) -> bool:
        extras = version.get("extras")

        if entry.get("context") in ("attachment", "forward"):
            return any(attachment.get("id") == entry.get("source_id") for attachment in extras.get("attachments") or [])

        if entry.get("context") == "sticker":
            return any(sticker.get("id") == entry.get("source_id") for sticker in extras.get("stickers") or [])

        # Leave out the signature at the end, as it changes
        return (entry.get("url") or "").split("?")[0] in json.dumps(extras.get("embeds") or [], ensure_ascii=False)

    first = next((version for version in versions if is_in(version)), None)
    removed = None

    if first:
        later = versions[versions.index(first) + 1:]
        removed = next((version for version in later if not is_in(version)), None)
    else:
        earlier = [version for version in versions if version.get("timestamp") <= entry.get("timestamp")]
        first = earlier[-1] if earlier else { "number": 0, "timestamp": entry.get("timestamp") }

    return {
        "number": first.get("number"),
        "timestamp": first.get("timestamp"),
        "removed_in": removed.get("number") if removed else None
    }
