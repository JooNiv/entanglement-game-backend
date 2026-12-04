#!/bin/bash
#SBATCH --job-name={job_name}
#SBATCH --account={account}
#SBATCH --partition={partition}
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=1
#SBATCH --mem-per-cpu=2G
#SBATCH --time={time_limit}
#SBATCH --output={job_dir}/stdout.log
#SBATCH --error={job_dir}/stderr.log

module use /appl/local/quantum/modulefiles
module load fiqci-vtt-qiskit
export DEVICES=({devices})
source "$RUN_SETUP"

cd {quoted_job_dir}
{command}
