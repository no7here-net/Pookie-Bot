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
# Changes page in wrapped

import discord
import time

from utilities import media
from utilities.embeds import Embeds
from utilities.output import Logger
from utilities.config import get_guild_config, get_emoji
from utilities.helpers import is_admin
from utilities.invites import process_verification, process_ban
from utilities.wrapped import build_page, get_pages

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

    # Verify button
    @discord.ui.button(
        style=discord.ButtonStyle.gray,
        emoji=discord.PartialEmoji.from_str(get_emoji("success")),
        custom_id="persistent_view:verify"
    )
    async def verify_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Grab verified role ID from config and check if the user has a role matching that ID
        server_config = get_guild_config(interaction.guild.id)
        verified_role_id = (server_config.get("roles") or {}).get("verified")

        # Block if they aren't verified or a bot admin
        if not (any(role.id == verified_role_id for role in interaction.user.roles) or is_admin(interaction.user.id)):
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
            await interaction.message.edit(embed=embed, view=None)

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
    async def ban_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Require bot admin / user ban perms to run ban action
        if not (interaction.user.guild_permissions.ban_members or is_admin(interaction.user.id)):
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
            await interaction.message.edit(embed=embed, view=None)

            # Respond to ephemeral thinking
            embed = Embeds.success(f"<@{user_id}> has been banned.")
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            Logger.warning(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) failed to initiate gatekeeper ban (Message ID: {interaction.message.id}).")

            embed = Embeds.error("Failed to ban the user.")
            await interaction.followup.send(embed=embed, ephemeral=True)

# Button on log posts for viewing saved media. The ID is part of the button itself, so it carries on working after a restart
class MediaButton(discord.ui.DynamicItem[discord.ui.Button], template=r"media:(?P<kind>message|user):(?P<id>\d+)"):
    def __init__(self, kind: str, reference_id: int):
        super().__init__(discord.ui.Button(
            style=discord.ButtonStyle.gray,
            label="View media" if kind == "message" else "View profile pictures",
            custom_id=f"media:{kind}:{reference_id}"
        ))
        self.kind = kind
        self.reference_id = reference_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["kind"], int(match["id"]))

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

# Privately shows saved media from a message, or someone's saved profile pictures. The interaction must already be deferred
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

    lines = []
    files = []

    # Messages can only have so many files & so much text
    for entry in entries[:10]:
        name = discord.utils.escape_markdown(entry.get("filename")[:80])
        file_hash = entry.get("file_hash")

        try:
            if entry.get("status") == "pending":
                lines.append(f"**{name}** - still being saved, try again shortly.")
            elif entry.get("status") == "failed":
                lines.append(f"**{name}** - couldn't be saved: {entry.get("error")}")
            elif entry.get("status") != "done" or entry.get("file_status") not in ("cached", "uploaded"):
                lines.append(f"**{name}** - purged.")
            elif entry.get("file_status") == "uploaded":
                lines.append(f"[{name}]({await media.create_link(file_hash)}) - {entry.get("size") / 1024 ** 2:.2f} MB")

            # Not in Backblaze yet, so send the copy on the disk if it's small enough for Discord
            elif media.get_local_path(file_hash) and entry.get("size") <= interaction.guild.filesize_limit:
                files.append(discord.File(media.get_local_path(file_hash), filename=entry.get("filename")))
                lines.append(f"**{name}** - attached, as it's still being uploaded.")
            else:
                lines.append(f"**{name}** - still being uploaded, try again shortly.")
        except Exception as e:
            Logger.warning(f"Failed to open saved media for \"{interaction.user.name}\" (ID: {interaction.user.id}) (Hash: {file_hash}). Check log.", str(e))
            lines.append(f"**{name}** - couldn't be opened right now.")

    # Links are long, so drop any that would overflow the embed description limit
    shown = len(lines)

    while sum(len(line) + 1 for line in lines[:shown]) > 3800:
        shown -= 1

    lines = lines[:shown]

    if len(entries) > shown:
        lines.append(f"...and {len(entries) - shown} more.")

    Logger.info(f"\"{interaction.user.name}\" (ID: {interaction.user.id}) viewed saved media (ID: {reference_id}).")

    embed = Embeds.info(f"Links stop working <t:{int(time.time() + media.LINK_DURATION)}:R>.\n\n" + "\n".join(lines))
    await interaction.followup.send(embed=embed, files=files, ephemeral=True)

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

    async def callback(self, interaction: discord.Interaction):
        # Prevent Discord timing out
        await interaction.response.defer()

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

    async def callback(self, interaction: discord.Interaction):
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
