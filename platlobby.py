# bot.py
import asyncio
import discord
from discord.ext import commands
from discord.ui import View, Button
import os
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
ROLE_NAME = "plat bot admins"
PREFIX = "!"
INPUT_TIMEOUT = 120  # not used for slash modal flow, kept for future

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix=PREFIX, intents=intents)

# In-memory store: message_id -> task data
TASKS = {}


def has_role(member: discord.Member, role_name: str) -> bool:
    return any(r.name == role_name for r in member.roles)


def render_progress_bar(done_count: int, total: int, length: int = 20) -> str:
    if total <= 0:
        return ""
    filled = int(length * done_count / total)
    bar = "█" * filled + "─" * (length - filled)
    percent = int(100 * done_count / total)
    return f"[{bar}] {percent}% ({done_count}/{total})"


class StageButtons(View):
    def __init__(self, message_id: int):
        super().__init__(timeout=None)
        self.message_id = message_id

    async def update_message(self, interaction: discord.Interaction):
        task = TASKS.get(self.message_id)
        if not task:
            await interaction.response.send_message("Task data not found.", ephemeral=True)
            return
        embed = build_task_embed(task)
        await interaction.message.edit(embed=embed, view=self)

    def add_stage_button(self, idx: int, name: str, done: bool):
        label = f"{idx+1}. {name}" + (" ✅" if done else "")
        button = Button(
            label=label,
            custom_id=f"stage:{self.message_id}:{idx}",
            style=discord.ButtonStyle.primary
        )

        async def callback(interaction: discord.Interaction):
            if not has_role(interaction.user, ROLE_NAME):
                await interaction.response.send_message("You don't have permission to update stages.", ephemeral=True)
                return
            task = TASKS.get(self.message_id)
            if not task:
                await interaction.response.send_message("Task no longer available.", ephemeral=True)
                return
            # toggle
            task["stages"][idx]["done"] = not task["stages"][idx]["done"]
            task["done_count"] = sum(1 for s in task["stages"] if s["done"])
            # refresh labels
            for i, child in enumerate(self.children):
                s = task["stages"][i]
                child.label = f"{i+1}. {s['name']}" + (" ✅" if s["done"] else "")
            await interaction.response.defer()
            await self.update_message(interaction)

        button.callback = callback
        self.add_item(button)


def build_task_embed(task: dict) -> discord.Embed:
    embed = discord.Embed(
        title=f"Task Progress — {task['category']}",
        color=discord.Color.blurple()
    )
    embed.add_field(name="Stage Count", value=str(len(task["stages"])), inline=True)
    embed.add_field(name="Completed", value=str(task["done_count"]), inline=True)
    embed.add_field(name="Stage Names", value=", ".join(s["name"] for s in task["stages"]), inline=False)
    embed.add_field(
        name="Progress",
        value=render_progress_bar(task["done_count"], len(task["stages"])),
        inline=False
    )
    embed.set_footer(text=f"Created by {task['created_by']} • Category: {task['category']}")
    return embed


@bot.event
async def on_ready():
    print("Ready:", bot.user)
    try:
        await bot.tree.sync()
        print("Slash commands synced.")
    except Exception as e:
        print("Slash sync error:", e)


# ===== Ephemeral (hidden) task setup via modal =====
class TaskSetupModal(discord.ui.Modal, title="Start Task"):
    category = discord.ui.TextInput(
        label="Category name",
        max_length=100,
        placeholder="e.g., SQ Qualifiers"
    )
    stage_count = discord.ui.TextInput(
        label="Number of stages",
        placeholder="e.g., 3"
    )
    stage_names = discord.ui.TextInput(
        label="Stage names (comma-separated)",
        style=discord.TextStyle.paragraph,
        placeholder="e.g., Check-in, Lobby, Results"
    )

    async def on_submit(self, interaction: discord.Interaction):
        # validate
        try:
            count = int(self.stage_count.value.strip())
            names = [s.strip() for s in self.stage_names.value.split(",") if s.strip()]
            if count <= 0 or len(names) != count:
                await interaction.response.send_message(
                    "Invalid input. Make sure stage count matches number of names.",
                    ephemeral=True
                )
                return
        except Exception:
            await interaction.response.send_message("Invalid stage count.", ephemeral=True)
            return

        stages = [{"name": n, "done": False} for n in names]
        task = {
            "category": self.category.value.strip(),
            "stages": stages,
            "done_count": 0,
            "created_by": str(interaction.user),
        }

        # Only the initiator sees this defer + confirmation
        await interaction.response.defer(ephemeral=True)

        # Post the visible progress embed in channel
        channel = interaction.channel
        embed = build_task_embed(task)

        # initial view (placeholder id), then rebind
        view = StageButtons(message_id=0)
        for idx, s in enumerate(stages):
            view.add_stage_button(idx, s["name"], s["done"])

        sent = await channel.send(embed=embed, view=view)
        TASKS[sent.id] = task

        view = StageButtons(message_id=sent.id)
        for idx, s in enumerate(stages):
            view.add_stage_button(idx, s["name"], s["done"])
        await sent.edit(view=view)

        await interaction.followup.send("Task created. Use the stage buttons to update progress.", ephemeral=True)


class OpenModalView(discord.ui.View):
    def __init__(self, owner_id: int):
        super().__init__(timeout=10)  # 10s window to open modal
        self.owner_id = owner_id
        self.message: discord.Message | None = None  # set after send

    @discord.ui.button(label="Open Task Form", style=discord.ButtonStyle.primary)
    async def open(self, btn: discord.ui.Button, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Not your session.", ephemeral=True)
            return
        await interaction.response.send_modal(TaskSetupModal())

    async def on_timeout(self):
        # edit the ephemeral original response
        try:
            if self.message:
                await self.message.edit(content="⏰ Timed out. Run /starttask again.", view=None)
        except:
            pass


@bot.tree.command(name="starttask", description="Create a task with hidden prompts (only you can see).")
async def starttask_slash(interaction: discord.Interaction):
    if not has_role(interaction.user, ROLE_NAME):
        await interaction.response.send_message("You must have the required role.", ephemeral=True)
        return

    view = OpenModalView(owner_id=interaction.user.id)
    await interaction.response.send_message(
        "Hidden setup: click to open the task form (10s). Only you can see this.",
        ephemeral=True,
        view=view,
    )
    try:
        view.message = await interaction.original_response()
    except:
        pass


# ===== Setup command for role creation (prefix) =====
@bot.command(name="plsetup")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def plsetup(ctx: commands.Context):
    guild = ctx.guild
    existing = discord.utils.get(guild.roles, name=ROLE_NAME)
    if existing:
        await ctx.reply("Setup was already completed, so this command can’t be used again.", mention_author=False)
        return
    try:
        await guild.create_role(name=ROLE_NAME, mentionable=True, reason=f"Created by {ctx.author}")
    except Exception as e:
        await ctx.reply(f"Failed to create role: {e}", mention_author=False)
        return
    await ctx.send(f"Created role **{ROLE_NAME}**.")


if __name__ == "__main__":
    bot.run(TOKEN)
