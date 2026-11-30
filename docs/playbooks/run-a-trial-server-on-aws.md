# Run a trial Server on AWS

`scripts/trial-ec2.sh` makes one throwaway Linux machine on AWS for trying a Server, and deletes it
again afterwards. Use it when a trial needs real Linux, for example a Server whose Warehouse is a
DuckDB file (see [Run stage and prod on a Mac](run-stage-and-prod-on-a-mac.md#before-you-start)
for why that can't run on a Mac).

It is a helper for trials in this repository, not a supported way to set up a Server. It is not part
of the `adops` package.

What `up` makes:

| Resource | Details |
|---|---|
| Machine | `m7i-flex.large` (2 cores, 8 GB), Ubuntu 24.04, named and tagged `adops-trial` |
| Disk | 20 GB gp3, deleted when the machine is deleted |
| Security group | `adops-trial`: SSH only, only from your public IP at the time you ran `up` |
| Key pair | `adops-trial`; the private key is saved at `~/.ssh/adops-trial.pem` |
| Budget alert (optional) | `adops-trial`: emails you once usage passes $15 |

Everything except the Budget carries the tag `Project=adops-trial`. That tag is how `down` finds what
to delete.

## Before you start

- **The AWS CLI and an `adops-trial` profile.** The script uses the profile `adops-trial` and the
  region `eu-north-1` by default. Log in first:

  ```sh
  aws login --profile adops-trial
  ```

  The login is short-lived. If it expires halfway through `up`, log in again and run `down` (see
  [When something goes wrong](#when-something-goes-wrong)).
- **The machine type must be free-tier eligible in your region.** `up` checks this and stops if it
  isn't. It never picks a different machine type for you.
- **You need at least 2 vCPUs of On-Demand quota.** `up` checks this too.

To use a different profile, region or key location, set these before running the script:

| Variable | Default |
|---|---|
| `AWS_PROFILE` | `adops-trial` |
| `AWS_REGION` | `eu-north-1` |
| `TRIAL_KEY_PATH` | `~/.ssh/adops-trial.pem` |

## Step 1 — Create the machine

From the repository root:

```sh
scripts/trial-ec2.sh up
```

`up` does these in order and stops at the first problem, before anything is created:

1. Checks your login, your vCPU quota and that `m7i-flex.large` is free-tier eligible.
2. Refuses to start if a previous `adops-trial` machine, security group, key pair or local key is
   still there. Run `down` first.
3. Asks whether to create the $15 Budget alert, and asks for an email address if you say yes. The
   address goes straight to AWS and is not saved anywhere. The alert counts usage *before* credits,
   because on the Free plan credits cover the bill and an alert on the net amount would never go off.

Then it creates the key pair, the security group and the machine, waits for the machine to start, and
prints the command to connect:

```text
  ssh -i ~/.ssh/adops-trial.pem ubuntu@<machine address>
```

## Step 2 — Wait for Docker to finish installing

The machine installs Docker, the Docker Compose plugin and git on its first boot, which takes a few
minutes. Connect, then wait for it:

```sh
cloud-init status --wait
```

When it prints `status: done`, `docker` and `git` are ready. If you connected before the install
finished, disconnect and connect again so that `docker` works without `sudo`.

From here, set up the Server as in [Promotion](promotion.md). Before you delete a machine whose
state you want to keep, back it up as in [Back up and restore a Server](back-up-and-restore-a-server.md).

## Step 3 — Delete everything

```sh
scripts/trial-ec2.sh down
```

`down` deletes every `adops-trial` resource, found by tag or by name:

1. Terminates the machine and waits until it is gone.
2. Deletes any leftover `adops-trial` disks.
3. Deletes the `adops-trial` security group. If AWS still says the group is in use, it retries for up
   to 2 minutes.
4. Deletes the `adops-trial` key pair and the local key file.
5. Deletes the `adops-trial` Budget alert, if there is one.

Then it checks again. It ends with `No adops-trial resources are left.`, or it lists what is still
there under `Still present:` and exits with an error. `down` is safe to run as often as you like.
With nothing to delete, it finishes straight away.

**Always run `down` when the trial is over.** The machine stops itself after 72 hours, but a stopped
machine's disk is still billed until it is deleted.

## Cost guards

- **The machine shuts itself down 72 hours after it first starts.** This is set once at first boot.
  If you start the machine again yourself afterwards, it does not shut itself down a second time.
- **The optional Budget alert** emails you once usage passes $15. It only warns you. It does not
  stop anything.
- **`down` deletes everything the script made.** Nothing is left behind to bill you.

## When something goes wrong

| What you see | What to do |
|---|---|
| `AWS credentials ... are missing or expired` | Run `aws login --profile adops-trial`, then run the command again. |
| `up` stopped halfway (login expired, network error) | Log in again, run `down` to clear what was made, then run `up` again. |
| `up` says something from a previous run still exists | Run `down`, then `up`. |
| `ssh` times out | Your public IP has probably changed since `up`, for example on a different network. SSH is only open to the IP you had then. Run `down` and `up` again from your current network. |
| `down` ends with `Still present:` | Run `down` again. If something is still left, delete it in the AWS console: EC2 lists the machine, disks, security group and key pair, and Billing lists the Budget. |
| `... security group is still in use after 2 minutes` | AWS is still releasing the network attachment of the deleted machine. Wait a minute and run `down` again. |
